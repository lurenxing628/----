"""Domain B 收口套件（正式计划、甘特、归档与读上下文域）：覆盖正式计划列表/工作台/任务/甘特图/产能/基线/导出、
多版本切换与历史版只读隔离、实际甘特工作台与导出（自制与外协口径）、公开令牌精确查找与快照防篡改契约。"""

from __future__ import annotations

import csv
import io
import json
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl
import pytest

from core.services.workbench.dashboard import analysis
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_deferred_operations,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_catalog_support import publish_official_plan
from tests.workbench.wb_run_support import (
    CANDIDATE_ADOPT_INTENT,
    candidate_adopt_service,
    run_job_service,
)
from tests.workbench.wb_web_api_support import delete_batch, withdraw_batch
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

API = "/api/workbench/v1"
STAMP = "2026-09-08 12:00:00"


def _run_and_adopt(
    client: Any,
    db_path: Path,
    *,
    schedule_batches: Tuple[str, ...],
    start_date: str,
    evaluated_at: datetime,
    key_prefix: str,
) -> Tuple[str, str]:
    """真实预检 + 求解 + 正式采用，返回 (new_plan_ref, candidate_ref)。"""
    with client.application.app_context():
        with closing(open_test_connection(str(db_path))) as conn:
            batch_refs = [
                conn.execute(
                    "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key=? AND active=1",
                    (bid,),
                ).fetchone()[0]
                for bid in schedule_batches
            ]
            settings = {
                "batch_refs": batch_refs,
                "start_date": start_date,
                "end_date": "2026-09-25",
                "ready_check": True,
                "missing_resource_policy": "auto_assign",
                "completed_policy": "preserve_actuals",
            }
            prepared = PreflightService(conn).evaluate_input(
                settings,
                material_day=evaluated_at.date().isoformat(),
                evaluated_at=evaluated_at,
            )
            assert not prepared.blockers, prepared.blockers
            input_ref = issue_preflight_input_token(prepared)
            runner = run_job_service(conn, clock=lambda: evaluated_at)
            preview = runner.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
            assert preview["capabilities"]["scheduling.run"] is True, preview
            bundle = runner.prepare_bundle(input_ref, run_ref=new_ref(), request_key=f"{key_prefix}-run")
            outcome = WorkbenchRunWorker(
                str(db_path), clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST
            ).execute_bundle(bundle)
            assert outcome.state == "complete", outcome
            cand_ref = outcome.public_head["candidates"][0]["candidate_ref"]
            adopter = candidate_adopt_service(conn, clock=lambda: evaluated_at)
            checked = adopter.preview(cand_ref)
            assert checked["validation"]["can_adopt"] is True, checked
            adopted = adopter.adopt(
                cand_ref,
                f"{key_prefix}-adopt",
                CANDIDATE_ADOPT_INTENT,
            )
            assert adopted["result"] == "committed", adopted
            return adopted["data"]["official_plan"]["plan_ref"], cand_ref


def _field_expected_summary(task: Dict[str, Any]) -> Dict[str, Any]:
    ex = task["execution"]
    return {
        "task_ref": task["task_ref"],
        "execution_state": ex["execution_state"],
        "active_report_count": len(ex["reports"]),
        "known_completed_quantity": ex["known_completed_quantity"],
        "unknown_quantity_count": ex["unknown_record_count"],
        "open_pause_ref": ex["open_pause"]["pause_ref"] if ex["open_pause"] else None,
    }


def _report_pause_and_publish(
    client: Any,
    db_path: Path,
    *,
    plan_ref: str,
    batch_id: str,
    reports: List[Dict[str, Any]],
    pause_at: datetime,
    schedule_batches: Tuple[str, ...],
    start_date: str,
    key_prefix: str,
) -> Tuple[str, str, str]:
    """真实分次报工 + register_pause + 求解与正式采用，返回 (new_plan_ref, candidate_ref, pause_ref)。"""
    tasks_resp = client.post(f"{API}/execution/tasks", json={"plan_ref": plan_ref})
    assert tasks_resp.status_code == 200, tasks_resp.get_json()
    target_task = next(row for row in tasks_resp.get_json()["data"]["tasks"] if row["batch_id"] == batch_id)
    task_ref = target_task["task_ref"]
    op_ref = target_task["operation_ref"]

    for idx, report_input in enumerate(reports, 1):
        detail = client.post(f"{API}/execution/tasks/{task_ref}", json={"plan_ref": plan_ref})
        assert detail.status_code == 200, detail.get_json()
        detail_task = detail.get_json()["data"]["task"]
        posted = client.post(
            f"{API}/execution/tasks/{task_ref}/reports",
            json={
                "request_key": f"{key_prefix}-rep-{idx}",
                "input": {**report_input, "expected_summary": _field_expected_summary(detail_task)},
            },
        )
        assert posted.status_code == 200, posted.get_json()

    with closing(open_test_connection(str(db_path))) as conn:
        pause_res = WorkbenchExecutionProgressService(conn, clock=lambda: pause_at).register_pause(
            op_ref,
            {
                "task_ref": task_ref,
                "execution_state": "partial",
                "previous_estimated_finish_at": None,
                "reason": "分次报工让机暂停",
                "declared_operator": "调度员",
            },
            request_key=f"{key_prefix}-pause",
        )
        assert pause_res["result"] == "committed", pause_res
        pause_ref = pause_res["data"]["pause_ref"]

    new_plan_ref, cand_ref = _run_and_adopt(
        client,
        db_path,
        schedule_batches=schedule_batches,
        start_date=start_date,
        evaluated_at=pause_at,
        key_prefix=key_prefix,
    )
    return new_plan_ref, cand_ref, pause_ref


def _write_plan_version(
    conn: Any,
    version: int,
    op_rows: List[Tuple[int, str, str, str, int, str, str, str]],
) -> str:
    """写入完整符合归档契约的正式计划版本（ScheduleHistory + VersionBatches + Schedule + Relations + CriticalChain）。"""
    plan_ref = new_ref()
    start_iso = min(row[5] for row in op_rows)
    end_iso = max(row[6] for row in op_rows)
    batch_ids = sorted({row[2] for row in op_rows})
    conn.execute(
        "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
        "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
        "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
        "plan_start_time, plan_end_time, end_includes_point, receipt_ref) "
        "VALUES (?, ?, ?, '2026-09-08T12:00:00', ?, ?, ?, '调度员', 'tester', 'seed', 'candidate_adoption', ?, "
        "'seed', ?, 'admission_official', '2026-09-08T12:00:00', 0, "
        '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
        "?, ?, 0, ?)",
        (
            version,
            plan_ref,
            start_iso,
            len(batch_ids),
            len(op_rows),
            f"seed-plan-v{version}",
            new_ref(),
            new_ref(),
            start_iso,
            end_iso,
            uuid.uuid4().hex,
        ),
    )
    heads = []
    for bid in batch_ids:
        b = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id=?",
            (bid,),
        ).fetchone()
        h = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            h[c] = b[c]
        heads.append(h)
    ScheduleVersionArchiveRepository(conn).create(version, encode_version_batches(heads), ())

    m_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
    ).fetchone()[0]
    o_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
    ).fetchone()[0]
    s_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='supplier' AND entity_key='PS1' AND active=1"
    ).fetchone()[0]
    ot_in = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-IN' AND active=1"
    ).fetchone()[0]
    ot_ext = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-EXT' AND active=1"
    ).fetchone()[0]

    task_refs: List[str] = []
    op_rel: Dict[str, List[str]] = {}
    prev_by_batch: Dict[str, str] = {}
    for op_id, op_code, bid, src, seq, s_iso, e_iso, prio in op_rows:
        tref = new_ref()
        task_refs.append(tref)
        op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
        ).fetchone()[0]
        preds = [prev_by_batch[bid]] if bid in prev_by_batch else []
        op_rel[op_ref] = preds
        prev_by_batch[bid] = op_ref
        is_ext = src == "external"
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "supplier_id, supplier_ref, supplier_label, retention_reason, basis_kind, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 4, 4, 4, 'run_admission', "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', 'planned', ?)",
            (
                version,
                tref,
                op_id,
                op_code,
                op_ref,
                s_iso,
                e_iso,
                datetime_to_us(datetime.fromisoformat(s_iso)),
                datetime_to_us(datetime.fromisoformat(e_iso)),
                bid,
                prio,
                seq,
                "热处理" if is_ext else "车削",
                ot_ext if is_ext else ot_in,
                "热处理" if is_ext else "车削",
                src,
                None if is_ext else 0,
                None if is_ext else 1800000000,
                None if is_ext else "PM1",
                None if is_ext else m_ref,
                None if is_ext else "数控车1",
                None if is_ext else "PO1",
                None if is_ext else o_ref,
                None if is_ext else "周工",
                "PS1" if is_ext else None,
                s_ref if is_ext else None,
                "外协厂1" if is_ext else None,
                STAMP,
            ),
        )
    conn.execute(
        "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (?, ?)",
        (version, json.dumps(op_rel)),
    )
    conn.execute(
        "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (?, ?, '[]')",
        (version, json.dumps([task_refs[0]])),
    )
    return plan_ref


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[str, str]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('PT-IN', '车削', 'internal', '', ?), ('PT-EXT', '热处理', 'external', '', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
            "VALUES ('PM1', '数控车1', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('PM1', 'PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES ('PO1', '周工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (11, 'PO1', 'PM1', 'expert', 'yes', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status, remark, created_at) "
            "VALUES ('PS1', '外协厂1', 86400000000, 'active', '', ?)",
            (STAMP,),
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('PS1', 'PT-EXT')")
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('PP1', '齿轮轴', '车削-热处理', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        tpl_ext_id = conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, "
            "status, created_at) "
            "VALUES ('PP1', 2, 'PT-EXT', '热处理', 'external', 'PS1', 86400000000, 'active', ?)",
            (STAMP,),
        ).lastrowid
        tpl_ext_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
            (str(tpl_ext_id),),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('PB1', 'PP1', '齿轮轴', 4, '2026-09-20', 'urgent', 'yes', '', 0, ?, ?), "
            "('PB2', 'PP1', '齿轮轴', 4, '2026-09-20', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(41, 'PB1_01', 'PB1', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?), "
            "(42, 'PB1_02', 'PB1', 2, 'PT-EXT', '热处理', 'external', NULL, NULL, 'PS1', NULL, NULL, 86400000000, ?), "
            "(43, 'PB2_01', 'PB2', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?), "
            "(44, 'PB2_02', 'PB2', 2, 'PT-EXT', '热处理', 'external', NULL, NULL, 'PS1', NULL, NULL, 86400000000, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchExternalContexts("
            "operation_id, part_no, sequence, template_operation_id, template_status, template_operation_ref, "
            "origin, captured_at) VALUES "
            "(42, 'PP1', 2, ?, 'active', ?, 'template_copy', ?), "
            "(44, 'PP1', 2, ?, 'active', ?, 'template_copy', ?)",
            (tpl_ext_id, tpl_ext_ref, STAMP, tpl_ext_id, tpl_ext_ref, STAMP),
        )
        p1 = _write_plan_version(
            conn,
            1,
            [
                (41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent"),
            ],
        )
        p2 = _write_plan_version(
            conn,
            2,
            [
                (41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent"),
                (42, "PB1_02", "PB1", "external", 2, "2026-09-09T10:00:00", "2026-09-10T10:00:00", "urgent"),
                (43, "PB2_01", "PB2", "internal", 1, "2026-09-09T10:00:00", "2026-09-09T12:00:00", "normal"),
                (44, "PB2_02", "PB2", "external", 2, "2026-09-09T12:00:00", "2026-09-10T12:00:00", "normal"),
            ],
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, (p1, p2)


def test_official_plan_list_workspace_tasks_gantt_capacity_baseline_export(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, p1, p2 = env
    # 1) 计划列表按版本展示全部正式版，并支持无状态 version 游标分页
    plans = client.get(f"{API}/plans")
    assert plans.status_code == 200, plans.get_json()
    plans_json = plans.get_json()
    assert set(plans_json["meta"]) == {"as_of"}
    plan_refs = {row["plan_ref"] for row in plans_json["data"]["plans"]}
    assert {p1, p2} <= plan_refs

    first_page = client.get(f"{API}/plans", query_string={"collection": "history", "size": 1})
    assert first_page.status_code == 200, first_page.get_json()
    first_data = first_page.get_json()["data"]
    assert [row["plan_ref"] for row in first_data["plans"]] == [p2]
    assert first_data["page"]["has_more"] is True
    cursor = first_data["page"]["next_cursor"]
    assert cursor == "2"
    second_page = client.get(f"{API}/plans", query_string={"collection": "history", "size": 1, "cursor": cursor})
    assert second_page.status_code == 200, second_page.get_json()
    second_data = second_page.get_json()["data"]
    assert [row["plan_ref"] for row in second_data["plans"]] == [p1]
    assert second_data["page"]["has_more"] is False and second_data["page"]["next_cursor"] is None

    # 2) v2 工作台、任务、甘特图、产能、基线与导出全部贯通
    ws = client.get(f"{API}/plans/{p2}/workspace")
    assert ws.status_code == 200, ws.get_json()
    ws_json = ws.get_json()
    assert set(ws_json["meta"]) == {"as_of", "source_stamp"}
    snap = {"as_of": ws_json["meta"]["as_of"], "source_stamp": ws_json["meta"]["source_stamp"]}
    ws_data = ws_json["data"]
    assert ws_data["gantt_graph"]["state"] == "available"
    assert ws_data["gantt_graph"]["node_count"] == 4

    tasks = client.get(f"{API}/plans/{p2}/tasks", query_string={})
    assert tasks.status_code == 200
    task_rows = tasks.get_json()["data"]["tasks"]
    task_refs = [task["task_ref"] for task in task_rows]
    assert len(task_refs) == 4 and len(set(task_refs)) == 4
    ws_task_refs = [task["task_ref"] for task in ws_data["tasks"]]
    assert ws_task_refs == task_refs

    graph = client.get(f"{API}/plans/{p2}/gantt-graph", query_string={})
    assert graph.status_code == 200
    gdata = graph.get_json()["data"]["gantt_graph"]
    assert len(gdata["nodes"]) == 4
    assert any(node.get("predecessor_operation_refs") for node in gdata["nodes"])
    _actual_only_keys = {
        "basis_kind",
        "entry_report_ref",
        "exit_report_ref",
        "pause_ref",
        "first_actual_start",
        "segments",
        "reservation",
    }
    assert all(_actual_only_keys.isdisjoint(node) for node in gdata["nodes"])
    assert all(task["is_paused_remainder"] is False for task in ws_data["tasks"])
    assert all(task["is_paused_remainder"] is False for task in task_rows)

    cap = client.get(f"{API}/plans/{p2}/capacity", query_string={})
    assert cap.status_code == 200
    cap_json = cap.get_json()
    assert cap_json["ok"] is True
    assert set(cap_json["meta"]) == {"as_of", "source_stamp"}
    assert cap_json["meta"]["source_stamp"] == ws_json["meta"]["source_stamp"]
    cap_hot = client.get(f"{API}/plans/{p2}/capacity", query_string={})
    assert cap_hot.status_code == 200
    assert cap_hot.get_json()["meta"]["source_stamp"] == ws_json["meta"]["source_stamp"]
    cap_cal = cap_json["data"]["calendar"]
    assert cap_cal["state"] == "available"
    with closing(open_test_connection(str(db_path))) as conn:
        pm1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
        ).fetchone()[0]
        po1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
        ).fetchone()[0]
    cal_by_ref = {row["resource_ref"]: row for row in cap_cal["resources"]}
    assert set(cal_by_ref) == {pm1_ref, po1_ref}
    assert (cal_by_ref[pm1_ref]["kind"], cal_by_ref[pm1_ref]["state"]) == ("machine", "available")
    assert (cal_by_ref[po1_ref]["kind"], cal_by_ref[po1_ref]["state"]) == ("operator", "available")
    assert cal_by_ref[pm1_ref]["windows"] and cal_by_ref[po1_ref]["windows"]

    base = client.get(f"{API}/plans/{p2}/baseline", query_string={})
    assert base.status_code == 200 and base.get_json()["ok"] is True
    base_data = base.get_json()["data"]
    assert base_data["state"] == "unavailable" and base_data["reason_code"] == "no_adoption_baseline"

    exp = client.get(f"{API}/plans/{p2}/export", query_string={"format": "csv", **snap})
    assert exp.status_code == 200 and "PB1" in exp.data.decode("utf-8-sig")
    assert exp.headers["X-Workbench-As-Of"] == snap["as_of"]
    assert {k.lower() for k in exp.headers.keys() if k.lower().startswith("x-workbench-")} == {
        "x-workbench-row-count",
        "x-workbench-as-of",
        "x-workbench-plan-ref",
    }

    # 3) A03: 修改工作日历后 /capacity 透出新 source_stamp（与旧首包不同），重读 workspace 后两处同戳
    cal_month = client.get(f"{API}/calendar/month", query_string={"year": 2026, "month": 9})
    assert cal_month.status_code == 200, cal_month.get_json()
    cal_data = cal_month.get_json()["data"]
    day_09 = next(day for day in cal_data["days"] if day["date"] == "2026-09-09")
    expected_day = (
        None
        if day_09["day_revision"] is None
        else {"calendar_ref": day_09["calendar_ref"], "revision": day_09["day_revision"]}
    )
    cal_up = client.post(
        f"{API}/calendar/upsert",
        json={
            "request_key": "wb-suite-b-plan-cap-stamp-001",
            "input": {
                "date": "2026-09-09",
                "expected_day": expected_day,
                "expected_default_revision": cal_data["default_revision"],
                "fields": {
                    "type": "work",
                    "periods": [{"start": "14:00", "end": "16:00"}],
                    "eff": 100,
                    "allowNormal": "yes",
                    "allowUrgent": "yes",
                    "note": "a03-stamp-shift",
                },
            },
        },
    )
    assert cal_up.status_code == 200, cal_up.get_json()
    cap_after = client.get(f"{API}/plans/{p2}/capacity", query_string={})
    assert cap_after.status_code == 200, cap_after.get_json()
    cap_after_stamp = cap_after.get_json()["meta"]["source_stamp"]
    assert cap_after_stamp != ws_json["meta"]["source_stamp"]
    ws_after = client.get(f"{API}/plans/{p2}/workspace")
    assert ws_after.status_code == 200, ws_after.get_json()
    assert ws_after.get_json()["meta"]["source_stamp"] == cap_after_stamp
    stale_exp = client.get(f"{API}/plans/{p2}/export", query_string={"format": "csv", **snap})
    assert stale_exp.status_code == 409 and stale_exp.get_json()["error"]["code"] == "snapshot_stale"

    # 4) 历史版本 v1 独立可读（仅 1 道工序）且非法 plan_ref 返 404
    ws_v1 = client.get(f"{API}/plans/{p1}/workspace")
    assert ws_v1.status_code == 200 and ws_v1.get_json()["data"]["gantt_graph"]["node_count"] == 1
    assert client.get(f"{API}/plans/{'0' * 48}/workspace").status_code == 404


def test_actual_gantt_workspace_and_export_with_real_reports(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, _, p2 = env
    with closing(open_test_connection(str(db_path))) as conn:
        m_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
        ).fetchone()[0]
        o_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
        ).fetchone()[0]

    # 读现场工作台拿合法写票并提交自制报工
    tasks_resp = client.post(f"{API}/execution/tasks", json={})
    assert tasks_resp.status_code == 200, tasks_resp.get_json()
    in_task = next(
        r for r in tasks_resp.get_json()["data"]["tasks"] if r["batch_id"] == "PB1" and r["source"] == "internal"
    )
    detail_resp = client.post(
        f"{API}/execution/tasks/{in_task['task_ref']}",
        json={"plan_ref": in_task["plan_ref"]},
    )
    assert detail_resp.status_code == 200, detail_resp.get_json()
    detail_task = detail_resp.get_json()["data"]["task"]
    ag_before = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2},
    )
    assert ag_before.status_code == 200, ag_before.get_json()
    stale_meta = ag_before.get_json()["meta"]
    rep = client.post(
        f"{API}/execution/tasks/{in_task['task_ref']}/reports",
        json={
            "request_key": "wb-suite-b-gantt-rep-001",
            "input": {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:30:00",
                "completed_quantity": 3,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": m_ref,
                "actual_operator_ref": o_ref,
                "remark": "gantt-actual",
                "expected_summary": _field_expected_summary(detail_task),
            },
        },
    )
    assert rep.status_code == 200, rep.get_json()

    def assert_actual_reservations(
        gantt_graph: Dict[str, Any],
        *,
        expected_nodes: List[Tuple[str, int]],
    ) -> None:
        nodes = gantt_graph["nodes"]
        assert sorted((node["batch_id"], node["sequence"]) for node in nodes) == expected_nodes
        by_seq = {node["sequence"]: node for node in nodes if node["batch_id"] == "PB1"}
        assert set(by_seq) == {1, 2}
        internal_node = by_seq[1]
        assert internal_node["task_ref"] == in_task["task_ref"]
        assert internal_node["operation_ref"] == in_task["operation_ref"]
        assert internal_node["reservation"] == {
            "start": "2026-09-09T08:00:00",
            "end": "2026-09-09T10:00:00",
            "machine_ref": m_ref,
            "operator_ref": o_ref,
            "retention_reason": "none",
        }
        external_node = by_seq[2]
        assert external_node["reservation"] == {
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-10T10:00:00",
            "machine_ref": None,
            "operator_ref": None,
            "retention_reason": "none",
        }

    ag = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2},
    )
    assert ag.status_code == 200, ag.get_json()
    ag_json = ag.get_json()
    assert set(ag_json["meta"]) == {"as_of", "source_stamp"}
    assert ag_json["meta"]["source_stamp"] != stale_meta["source_stamp"]
    assert len(ag_json["data"]["items"]) >= 1
    assert_actual_reservations(
        ag_json["data"]["gantt_graph"],
        expected_nodes=[("PB1", 1), ("PB1", 2), ("PB2", 1), ("PB2", 2)],
    )

    ag_narrow = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2, "batch_ids": ["PB1"]},
    )
    assert ag_narrow.status_code == 200, ag_narrow.get_json()
    assert_actual_reservations(
        ag_narrow.get_json()["data"]["gantt_graph"],
        expected_nodes=[("PB1", 1), ("PB1", 2)],
    )

    ag_pb2 = client.post(
        f"{API}/actual-gantt",
        json={"plan_ref": p2, "batch_ids": ["PB2"]},
    )
    assert ag_pb2.status_code == 200, ag_pb2.get_json()
    pb2_nodes = ag_pb2.get_json()["data"]["gantt_graph"]["nodes"]
    assert sorted((node["batch_id"], node["sequence"]) for node in pb2_nodes) == [
        ("PB1", 1),
        ("PB2", 1),
        ("PB2", 2),
    ]

    ag_stale_exp = client.post(
        f"{API}/actual-gantt/export",
        json={
            "plan_ref": p2,
            "format": "csv",
            "as_of": stale_meta["as_of"],
            "source_stamp": stale_meta["source_stamp"],
        },
    )
    assert ag_stale_exp.status_code == 409, ag_stale_exp.get_json()
    assert ag_stale_exp.get_json()["error"]["code"] == "snapshot_stale"

    ag_exp = client.post(
        f"{API}/actual-gantt/export",
        json={
            "plan_ref": p2,
            "format": "csv",
            "as_of": ag_json["meta"]["as_of"],
            "source_stamp": ag_json["meta"]["source_stamp"],
        },
    )
    assert ag_exp.status_code == 200
    assert ag_exp.headers["X-Workbench-As-Of"] == ag_json["meta"]["as_of"]
    assert {k.lower() for k in ag_exp.headers.keys() if k.lower().startswith("x-workbench-")} == {
        "x-workbench-as-of",
        "x-workbench-row-count",
        "x-workbench-operation-count",
    }
    exp_rows = list(csv.DictReader(io.StringIO(ag_exp.data.decode("utf-8-sig"))))
    pb1_turn = [row for row in exp_rows if row["批次"] == "PB1" and row["工序"] == "1 车削"]
    assert len(pb1_turn) == 1
    assert (
        pb1_turn[0]["计划应做"],
        pb1_turn[0]["本次数量"],
        pb1_turn[0]["剩余数量"],
        pb1_turn[0]["有效工时（小时）"],
        pb1_turn[0]["备注"],
    ) == ("4", "3", "1", "1.5", "gantt-actual")


def test_utilization_frozen_segments_downtime_and_actual_gantt_in_use_isolation(
    env: Tuple[Any, Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B01+B02+actual_gantt：默认窗走 selected_window_days、冻结实占+计划余段同工序去重、停机与当前实际甘特排除已撤出批次，并覆盖正式与候选甘特报工空档。"""
    client, db_path, p1, p2 = env
    # 撤出 PB2 前先取两张报表的版本戳，撤出后两导出均须因正式版在用底盘变化报 409 snapshot_stale。
    util_v2_meta = client.get(f"{API}/reports/utilization").get_json()["meta"]
    dt_v2_meta = client.get(f"{API}/reports/downtime").get_json()["meta"]

    with closing(open_test_connection(str(db_path))) as conn:
        withdraw_batch(conn, "PB2")
        conn.commit()

    for path, meta in (
        (f"{API}/reports/utilization/export", util_v2_meta),
        (f"{API}/reports/downtime/export", dt_v2_meta),
    ):
        stale = client.get(
            path,
            query_string={"format": "csv", "as_of": meta["as_of"], "source_stamp": meta["source_stamp"]},
        )
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,"
            "start_us,end_us,reason_code,status) VALUES (?,'PM1',"
            "'2026-09-09 10:00:00','2026-09-09 12:00:00',?,?,'maintenance','active')",
            (new_ref(), datetime_to_us(datetime(2026, 9, 9, 10)), datetime_to_us(datetime(2026, 9, 9, 12))),
        )
        conn.commit()

    ag_cur = client.post(f"{API}/actual-gantt", json={"plan_ref": p2})
    assert ag_cur.status_code == 200
    assert {item["task"]["batch_id"] for item in ag_cur.get_json()["data"]["items"]} == {"PB1"}
    ag_hist = client.post(f"{API}/actual-gantt", json={"plan_ref": p1})
    assert ag_hist.status_code == 200 and len(ag_hist.get_json()["data"]["items"]) == 1

    dt_resp = client.get(f"{API}/reports/downtime")
    assert dt_resp.status_code == 200, dt_resp.get_json()
    dt_row = next(r for r in dt_resp.get_json()["data"]["rows"] if "PM1" in r["resource_label"])
    assert (dt_row["downtime_hours"], dt_row["schedule_overlap_hours"], dt_row["schedule_overlap_count"]) == (
        2.0,
        0.0,
        0,
    )

    # 经真实分次报工 + register_pause + 求解采用构造 v3：
    # PB1_01 含两段真实冻结实占（9/9 PM1 08:00-09:30 与 PM2 09:30-10:30）+ 计划余段（9/10 PM2 08:00-10:00），
    # 撤出 PB2 同在 Schedule 中但不计入利用率；v3 发布后回看实际含 PB2 的历史版 v2（p2）须完整保留 PB1 与 PB2。
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Machines(machine_id,name,category,status,remark,created_at,updated_at) "
            "VALUES ('PM2','立加二号','precision','active','', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('PM2','PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id,name,status,max_concurrent_machines,created_at,updated_at) "
            "VALUES ('PO2','李四','active',1,?,?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary) VALUES ('PO2','PM2','yes')")
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json,remark) "
            "VALUES ('2026-09-10','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\"}]','')"
        )
        conn.execute("UPDATE BatchOperations SET machine_id='PM2', operator_id='PO2', unit_us=3600000000 WHERE id=41")
        res_refs = {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                "SELECT kind, entity_key, ref FROM WorkbenchEntityRefs "
                "WHERE active=1 AND ((kind='machine' AND entity_key IN ('PM1','PM2')) "
                "OR (kind='operator' AND entity_key IN ('PO1','PO2')))"
            )
        }
        conn.commit()

    p3, _cand3_ref, _ = _report_pause_and_publish(
        client,
        db_path,
        plan_ref=p2,
        batch_id="PB1",
        reports=[
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:30:00",
                "completed_quantity": 1,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": res_refs[("machine", "PM1")],
                "actual_operator_ref": res_refs[("operator", "PO1")],
                "remark": "split-seg-1",
            },
            {
                "actual_start": "2026-09-09T09:30:00",
                "actual_end": "2026-09-09T10:30:00",
                "completed_quantity": 1,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": res_refs[("machine", "PM2")],
                "actual_operator_ref": res_refs[("operator", "PO2")],
                "remark": "split-seg-2",
            },
        ],
        pause_at=datetime(2026, 9, 9, 10, 30),
        schedule_batches=("PB1", "PB2"),
        start_date="2026-09-10",
        key_prefix="wb-suite-b-util-v3",
    )

    with closing(open_test_connection(str(db_path))) as conn:
        withdraw_batch(conn, "PB2")
        conn.commit()

    # 逐日明细保留历史换机、换人的实占。PM2/PO2 的实占与计划同属一道任务，每页只读它一次。
    scanned = []
    prepare = analysis.prepare_resource_days_narrow

    def track_tasks(tasks, **kwargs):
        scanned.append([task.batch_id for task in tasks])
        return prepare(tasks, **kwargs)

    monkeypatch.setattr(analysis, "prepare_resource_days_narrow", track_tasks)
    for key, outside, batches in (
        (("machine", "PM1"), 0.5, ["PB1", "PB2"]),
        (("operator", "PO1"), 0.5, ["PB1", "PB2"]),
        (("machine", "PM2"), 0.0, ["PB1"]),
        (("operator", "PO2"), 0.0, ["PB1"]),
    ):
        query = {"section": "resource_days", "resource_ref": res_refs[key], "size": 1}
        for number, expected in enumerate((("2026-09-09", 1.0, outside), ("2026-09-10", 2.0, 0.0)), 1):
            scanned.clear()
            response = client.get(f"{API}/dashboard/analysis", query_string=dict(query, page=number))
            assert response.status_code == 200, response.get_json()
            body = response.get_json()
            (day,) = body["data"]["resources"][0]["days"]
            assert (day["date"], day["occupied_hours"], day["outside_calendar_hours"]) == expected
            assert scanned == [batches]

    # v3 成为当前正式版后，回看历史版 v2（p2）须完整包含 PB1 与 PB2（不误套当前版在用过滤）。
    ag_v2_hist = client.post(f"{API}/actual-gantt", json={"plan_ref": p2})
    assert ag_v2_hist.status_code == 200
    assert {item["task"]["batch_id"] for item in ag_v2_hist.get_json()["data"]["items"]} == {"PB1", "PB2"}

    # 仅查 9/9 单日窗口（计划余段在 9/10，仅冻结实占段与 9/9 相交）须命中两台设备冻结负荷。
    day9 = client.get(
        f"{API}/reports/utilization", query_string={"window_date_from": "2026-09-09", "window_date_to": "2026-09-09"}
    ).get_json()["data"]
    day9_by_label = {r["resource_label"]: r for r in day9["rows"] if r["resource_kind"] == "machine"}
    assert (
        day9_by_label["PM1 · 数控车1"]["hours"],
        day9_by_label["PM1 · 数控车1"]["outside_calendar_hours"],
        day9_by_label["PM1 · 数控车1"]["task_count"],
    ) == (1.0, 0.5, 1)
    assert (day9_by_label["PM2 · 立加二号"]["hours"], day9_by_label["PM2 · 立加二号"]["task_count"]) == (1.0, 1)

    util = client.get(f"{API}/reports/utilization")
    assert util.status_code == 200, util.get_json()
    util_json = util.get_json()
    udata = util_json["data"]
    assert udata["scope"]["window_date_from"] == "2026-09-09"
    assert udata["scope"]["window_date_to"] >= "2026-09-10"
    by_label = {r["resource_label"]: r for r in udata["rows"] if r["resource_kind"] == "machine"}
    assert (
        by_label["PM1 · 数控车1"]["hours"],
        by_label["PM1 · 数控车1"]["outside_calendar_hours"],
        by_label["PM1 · 数控车1"]["task_count"],
    ) == (1.0, 0.5, 1)
    assert (by_label["PM2 · 立加二号"]["hours"], by_label["PM2 · 立加二号"]["task_count"]) == (3.0, 1)

    # B01：PB2 在 v3 已撤出，重取两表版本戳后再删除 PB2（改 batch_operations），两表导出仍返回 200。
    util_meta = util_json["meta"]
    dt_meta = client.get(f"{API}/reports/downtime").get_json()["meta"]
    with closing(open_test_connection(str(db_path))) as conn:
        delete_batch(conn, "PB2")
        conn.commit()
    util_ok = client.get(
        f"{API}/reports/utilization/export",
        query_string={"format": "csv", "as_of": util_meta["as_of"], "source_stamp": util_meta["source_stamp"]},
    )
    dt_ok = client.get(
        f"{API}/reports/downtime/export",
        query_string={"format": "csv", "as_of": dt_meta["as_of"], "source_stamp": dt_meta["source_stamp"]},
    )
    assert util_ok.status_code == 200 and util_ok.headers["X-Workbench-As-Of"] == util_meta["as_of"]
    assert dt_ok.status_code == 200 and dt_ok.headers["X-Workbench-As-Of"] == dt_meta["as_of"]


def test_plan_export_exact_source_stamp_and_padded_or_stale_rejection(env: Tuple[Any, Path, str, str]) -> None:
    client, _, _, p2 = env
    ws = client.get(f"{API}/plans/{p2}/workspace")
    assert ws.status_code == 200
    ws_meta = ws.get_json()["meta"]
    assert set(ws_meta) == {"as_of", "source_stamp"}
    as_of = ws_meta["as_of"]
    stamp = ws_meta["source_stamp"]
    parts = stamp.split(",")
    assert len(parts) == 14
    stale_stamp = ",".join([str(int(parts[0]) + 1), *parts[1:]])
    # 首尾带空白或过旧的 source_stamp 必须按 snapshot_stale 拒绝，绝不悄悄 strip 放行
    for bad_stamp in (" " + stamp, stamp + " ", "\t" + stamp, stale_stamp):
        bad = client.get(
            f"{API}/plans/{p2}/export",
            query_string={"format": "csv", "as_of": as_of, "source_stamp": bad_stamp},
        )
        assert bad.status_code == 409 and bad.get_json()["error"]["code"] == "snapshot_stale"
    # 原精确 source_stamp 仍然有效，并回写 X-Workbench-As-Of
    ok = client.get(
        f"{API}/plans/{p2}/export",
        query_string={"format": "csv", "as_of": as_of, "source_stamp": stamp},
    )
    assert ok.status_code == 200
    assert ok.headers["X-Workbench-As-Of"] == as_of


def test_official_plan_csv_appends_zero_task_delivery_batches(env: Tuple[Any, Path, str, str]) -> None:
    """正式计划含无任务交付批次时：CSV 追加 29 列差集行并计入 X-Workbench-Row-Count，XLSX 主表仅含任务、批次超期核对含全部批次。"""
    client, db_path, _, _ = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) VALUES "
            "('PB-ZERO', 'PP1', '齿轮轴', 4, '2026-09-10', 'normal', 'no', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) VALUES "
            "(45, 'PB-ZERO_01', 'PB-ZERO', 1, 'PT-IN', '车削', 'internal', 'PM1', 'PO1', NULL, 0, 1800000000, NULL, ?)",
            (STAMP,),
        )
        p3 = _write_plan_version(
            conn,
            3,
            [(41, "PB1_01", "PB1", "internal", 1, "2026-09-09T08:00:00", "2026-09-09T10:00:00", "urgent")],
        )
        # 在 V3 归档批次头与待料工序中纳入无任务批次 PB-ZERO（对应整批待料未排场景）。
        b = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='PB-ZERO'"
        ).fetchone()
        zero_head = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            zero_head[c] = b[c]
        zero_op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='45'"
        ).fetchone()[0]
        ot_in = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='PT-IN' AND active=1"
        ).fetchone()[0]
        deferred_row = {
            "operation_ref": zero_op_ref,
            "op_code": "PB-ZERO_01",
            "batch_ref": b["batch_ref"],
            "batch_id": "PB-ZERO",
            "seq": 1,
            "op_type_name": "车削",
            "op_type_ref": ot_in,
            "op_type_label": "车削",
            "source": "internal",
            "setup_us": 0,
            "unit_us": 1800000000,
            "ext_us": None,
            "quantity": 4,
            "batch_quantity": 4,
            "quantity_basis": "run_admission",
            "supplier_id": None,
            "supplier_ref": None,
            "supplier_label": None,
            "reason": "material_not_ready",
        }
        ScheduleVersionArchiveRepository(conn).create(
            3, encode_version_batches([zero_head]), encode_deferred_operations([deferred_row])
        )
        conn.execute("UPDATE ScheduleHistory SET batch_count=2 WHERE version=3")
        conn.commit()

    ws = client.get(f"{API}/plans/{p3}/workspace")
    assert ws.status_code == 200, ws.get_json()
    snap = {"as_of": ws.get_json()["meta"]["as_of"], "source_stamp": ws.get_json()["meta"]["source_stamp"]}

    csv_resp = client.get(f"{API}/plans/{p3}/export", query_string={"format": "csv", **snap})
    assert csv_resp.status_code == 200
    assert csv_resp.headers["X-Workbench-Row-Count"] == "2"
    rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    assert len(rows[0]) == 29 and len(rows) == 3
    assert [row[0] for row in rows[1:]] == ["PB1", "PB-ZERO"]
    zero_row = rows[2]
    assert len(zero_row) == 29
    assert zero_row[1:11] == [""] * 10

    xlsx_resp = client.get(f"{API}/plans/{p3}/export", query_string={"format": "xlsx", **snap})
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.headers["X-Workbench-Row-Count"] == "1"
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.data), read_only=True, data_only=True)
    try:
        task_rows = list(wb["计划任务"].iter_rows(values_only=True))
        diag_rows = list(wb["批次超期核对"].iter_rows(values_only=True))
    finally:
        wb.close()
    assert [r[0] for r in task_rows[1:]] == ["PB1"]
    assert [r[0] for r in diag_rows[1:]] == ["PB-ZERO", "PB1"]


def test_g07_plan_graph_skips_frozen_segments_ui09_paused_flag_and_p05_frozen_labels(
    env: Tuple[Any, Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G07 + UI-09 + P05/E01：真实分次报工+暂停+发布下，正式计划图不查冻结段也不出执行锚点、直出 is_paused_remainder、改名后实际甘特保冻结名。"""
    client, db_path, _, _ = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Machines(machine_id,name,category,status,remark,created_at,updated_at) "
            "VALUES ('PM3','旧三号车床','precision','active','', ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('PM3','PT-IN')")
        conn.execute(
            "INSERT INTO Operators(operator_id,name,status,max_concurrent_machines,created_at,updated_at) "
            "VALUES ('PO3','旧陈工','active',1,?,?)",
            (STAMP, STAMP),
        )
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary) VALUES ('PO3','PM3','yes')")
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json,remark) "
            "VALUES ('2026-09-10','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\"}]','')"
        )
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,priority,ready_status,"
            "remark,pinned,created_at,updated_at) VALUES "
            "('PB-FRZ','PP1','齿轮轴',4,'2026-09-20','normal','yes','',0,?,?)",
            (STAMP, STAMP),
        )
        op_frz = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,"
            "machine_id,operator_id,supplier_id,setup_us,unit_us,ext_us,created_at) VALUES "
            "('PB-FRZ_01','PB-FRZ',1,'PT-IN','车削','internal','PM3','PO3',NULL,0,1800000000,NULL,?)",
            (STAMP,),
        ).lastrowid
        p3_seed = publish_official_plan(
            conn,
            3,
            [
                {
                    "op_id": op_frz,
                    "machine_id": "PM3",
                    "operator_id": "PO3",
                    "start_time": "2026-09-09T08:00:00",
                    "end_time": "2026-09-09T10:00:00",
                },
                {
                    "op_id": 41,
                    "machine_id": "PM1",
                    "operator_id": "PO1",
                    "start_time": "2026-09-09T10:00:00",
                    "end_time": "2026-09-09T12:00:00",
                },
            ],
        )
        pm1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM1' AND active=1"
        ).fetchone()[0]
        po1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO1' AND active=1"
        ).fetchone()[0]
        pm3_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='PM3' AND active=1"
        ).fetchone()[0]
        po3_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='PO3' AND active=1"
        ).fetchone()[0]
        conn.commit()

    # 真实部分报工（PM3/PO3 9/9 08:00-09:00）+ register_pause + 求解采用生成 v4（p4_paused）
    p4_paused, _cand4_ref, pause_ref = _report_pause_and_publish(
        client,
        db_path,
        plan_ref=p3_seed,
        batch_id="PB-FRZ",
        reports=[
            {
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:00:00",
                "completed_quantity": 2,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": pm3_ref,
                "actual_operator_ref": po3_ref,
                "remark": "frz-part-1",
            },
        ],
        pause_at=datetime(2026, 9, 9, 9, 0),
        schedule_batches=("PB-FRZ", "PB1"),
        start_date="2026-09-10",
        key_prefix="wb-suite-b-g07-v4",
    )

    # UI-09: v4 工作台直出 is_paused_remainder（仅带真实 pause_ref 的 PB-FRZ 为 True，PB1 为 False）
    ws4 = client.get(f"{API}/plans/{p4_paused}/workspace")
    assert ws4.status_code == 200, ws4.get_json()
    by_batch_seq = {(t["batch_id"], t["sequence"]): t for t in ws4.get_json()["data"]["tasks"]}
    assert by_batch_seq[("PB-FRZ", 1)]["is_paused_remainder"] is True
    assert by_batch_seq[("PB1", 1)]["is_paused_remainder"] is False

    # G07: 正式计划 gantt-graph（全版与窄窗）均 0 次调用 list_frozen_segments 且不输出执行锚点字段，但窄窗仍靠 frozen_window_ops 命中冻结段所在批次
    frozen_calls = []
    orig_list_frozen = ScheduleVersionArchiveRepository.list_frozen_segments

    def spy_list_frozen(self, *args, **kwargs):
        frozen_calls.append((args, kwargs))
        return orig_list_frozen(self, *args, **kwargs)

    monkeypatch.setattr(ScheduleVersionArchiveRepository, "list_frozen_segments", spy_list_frozen)

    full_graph = client.get(f"{API}/plans/{p4_paused}/gantt-graph", query_string={})
    assert full_graph.status_code == 200, full_graph.get_json()
    assert frozen_calls == []
    actual_only_keys = {
        "basis_kind",
        "entry_report_ref",
        "exit_report_ref",
        "pause_ref",
        "first_actual_start",
        "segments",
        "reservation",
    }
    full_nodes = full_graph.get_json()["data"]["gantt_graph"]["nodes"]
    assert len(full_nodes) == len(ws4.get_json()["data"]["tasks"])
    assert all(actual_only_keys.isdisjoint(node) for node in full_nodes)

    narrow_params = {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T09:30:00"}
    narrow_ws = client.get(f"{API}/plans/{p4_paused}/workspace", query_string=narrow_params)
    assert narrow_ws.status_code == 200
    frozen_calls.clear()
    narrow_graph = client.get(
        f"{API}/plans/{p4_paused}/gantt-graph",
        query_string={**narrow_params},
    )
    assert narrow_graph.status_code == 200
    assert frozen_calls == []
    narrow_nodes = narrow_graph.get_json()["data"]["gantt_graph"]["nodes"]
    assert any(node["batch_id"] == "PB-FRZ" for node in narrow_nodes)
    assert all(actual_only_keys.isdisjoint(node) for node in narrow_nodes)

    # G07 反面：actual-gantt 必须仍加载冻结段与 reservation
    ag4_paused = client.post(f"{API}/actual-gantt", json={"plan_ref": p4_paused})
    assert ag4_paused.status_code == 200, ag4_paused.get_json()
    assert len(frozen_calls) >= 1
    ag4_frz = next(n for n in ag4_paused.get_json()["data"]["gantt_graph"]["nodes"] if n["batch_id"] == "PB-FRZ")
    assert len(ag4_frz["segments"]) == 1 and ag4_frz["pause_ref"] == pause_ref and "reservation" in ag4_frz

    # 补齐 PB-FRZ 剩余 2 件报工（PM1/PO1 完工），再改名 PM3/PO3 并发布 v5（execution_seed）
    frz_tasks = client.post(f"{API}/execution/tasks", json={"plan_ref": p4_paused})
    assert frz_tasks.status_code == 200, frz_tasks.get_json()
    frz_task = next(r for r in frz_tasks.get_json()["data"]["tasks"] if r["batch_id"] == "PB-FRZ")
    frz_detail = client.post(f"{API}/execution/tasks/{frz_task['task_ref']}", json={"plan_ref": p4_paused})
    assert frz_detail.status_code == 200, frz_detail.get_json()
    frz_detail_task = frz_detail.get_json()["data"]["task"]
    frz_rep = client.post(
        f"{API}/execution/tasks/{frz_task['task_ref']}/reports",
        json={
            "request_key": "wb-suite-b-g07-p05-frz-complete",
            "input": {
                "actual_start": "2026-09-10T08:00:00",
                "actual_end": "2026-09-10T09:00:00",
                "completed_quantity": 2,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": pm1_ref,
                "actual_operator_ref": po1_ref,
                "remark": "frz-done",
                "expected_summary": _field_expected_summary(frz_detail_task),
            },
        },
    )
    assert frz_rep.status_code == 200, frz_rep.get_json()

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("UPDATE Machines SET name='新三号车床' WHERE machine_id='PM3'")
        conn.execute("UPDATE Operators SET name='新陈工' WHERE operator_id='PO3'")
        conn.commit()
    p5, cand5_ref = _run_and_adopt(
        client,
        db_path,
        schedule_batches=("PB-FRZ", "PB1"),
        start_date="2026-09-10",
        evaluated_at=datetime(2026, 9, 10, 9, 0),
        key_prefix="wb-suite-b-g07-v5",
    )

    # R1-S01: 覆盖正式计划与候选甘特在分次报工空档窗（9/9 10:00-23:00，位于两笔真实报工 9/9 08:00-09:00 与 9/10 08:00-09:00 之间）
    # 均匹配到整道包络入窗的 PB-FRZ，且其全部占用段均在空档外（设备/人员视图触发 GanttEmpty 引导）。
    gap_window = {"range_start": "2026-09-09T10:00:00", "range_end": "2026-09-09T23:00:00"}
    off_gap = client.get(f"{API}/plans/{p5}/workspace", query_string=gap_window)
    assert off_gap.status_code == 200, off_gap.get_json()
    off_frz = [t for t in off_gap.get_json()["data"]["tasks"] if t["batch_id"] == "PB-FRZ"]
    assert len(off_frz) == 1 and len(off_frz[0]["occupied_segments"]) == 2
    assert all(
        seg["end"] <= gap_window["range_start"] or seg["start"] >= gap_window["range_end"]
        for seg in off_frz[0]["occupied_segments"]
    )
    cand_gap = client.get(f"{API}/scheduling/candidates/{cand5_ref}/workspace", query_string=gap_window)
    assert cand_gap.status_code == 200, cand_gap.get_json()
    cand_frz = [t for t in cand_gap.get_json()["data"]["tasks"] if t["batch_label"] == "PB-FRZ"]
    assert len(cand_frz) == 1 and len(cand_frz[0]["occupied_segments"]) == 2
    assert all(
        seg["end"] <= gap_window["range_start"] or seg["start"] >= gap_window["range_end"]
        for seg in cand_frz[0]["occupied_segments"]
    )

    # P05/E01: v5 的 PB-FRZ 沿用 v4 计划基准（冻结计划名仍为旧三号车床/旧陈工），CSV 计划侧搜索与导出均保冻结旧名
    ag5 = client.post(f"{API}/actual-gantt", json={"plan_ref": p5})
    assert ag5.status_code == 200, ag5.get_json()
    ag5_json = ag5.get_json()
    item_frz = next(it for it in ag5_json["data"]["items"] if it["task"]["batch_id"] == "PB-FRZ")
    assert (item_frz["task"]["machine_label"], item_frz["task"]["operator_label"]) == ("旧三号车床", "旧陈工")

    ag5_exp = client.post(
        f"{API}/actual-gantt/export",
        json={
            "plan_ref": p5,
            "format": "csv",
            "as_of": ag5_json["meta"]["as_of"],
            "source_stamp": ag5_json["meta"]["source_stamp"],
            "local_query": "旧三号车床",
        },
    )
    assert ag5_exp.status_code == 200
    exp_rows = list(csv.DictReader(io.StringIO(ag5_exp.data.decode("utf-8-sig"))))
    assert len(exp_rows) == 2 and all(row["批次"] == "PB-FRZ" for row in exp_rows)
    assert all((row["计划设备"], row["计划人员"]) == ("PM3 · 旧三号车床", "PO3 · 旧陈工") for row in exp_rows)
