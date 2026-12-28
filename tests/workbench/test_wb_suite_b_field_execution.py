"""Domain B 收口套件（现场报工、执行账本与报表域）：覆盖现场任务列表与详情、分次报工录入/补录/更正/
撤销预检与撤销冲销及完工数量守恒、冲突校验（时间重叠/超量/临时顶岗）、报工 XLSX 模板/导出/导入预检确认、
现场完工预计与暂停/取消暂停、以及生产分析与标准报表（overdue/downtime/utilization/official-review）口径。"""

from __future__ import annotations

import csv
import json
import uuid
from contextlib import closing
from datetime import date, datetime
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, Set, Tuple

import openpyxl
import pytest

from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_version_archive_repo import (
    VERSION_HEAD_FIELDS,
    ScheduleVersionArchiveRepository,
    encode_version_batches,
)
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.wb_web_api_support import seeded_db_path as seeded_db_path
from tests.workbench.wb_web_api_support import seeded_env as seeded_env
from web.runtime_host import install_wall_clock

API = "/api/workbench/v1"
EXEC = API + "/execution"
STAMP = "2026-09-08 12:00:00"


@pytest.fixture(scope="module")
def seeded_db(tmp_path_factory: pytest.TempPathFactory) -> Tuple[Path, Tuple[str, str]]:
    path = clone_schema_db(tmp_path_factory.mktemp("seed") / "template.db")
    with closing(open_test_connection(str(path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES "
            "('FT1', '车削', 'internal', '', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) VALUES "
            "('FM1', '车床1', 'precision', 'active', '', ?, ?), "
            "('FM2', '车床2', 'precision', 'active', '', ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('FM1', 'FT1'), ('FM2', 'FT1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) VALUES "
            "('FO1', '赵工', 'active', 1, '', ?, ?), "
            "('FO2', '钱工', 'active', 1, '', ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) VALUES "
            "(11, 'FO1', 'FM1', 'expert', 'yes', ?), (12, 'FO2', 'FM2', 'expert', 'yes', ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
            "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
            "VALUES ('FP1', '端盖', '车削', 'yes', '', ?, ?, ?, ?, ?)",
            (STAMP, STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) "
            "VALUES ('FB1', 'FP1', '端盖', 10, '2026-09-08', 'urgent', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, setup_us, unit_us, created_at) "
            "VALUES (61, 'FB1_01', 'FB1', 1, 'FT1', '车削', 'internal', 'FM1', 'FO1', 0, 1800000000, ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO MachineDowntimes(id, downtime_ref, machine_id, start_time, end_time, "
            "start_us, end_us, reason_code, reason_detail, status, created_at, updated_at) "
            "VALUES (71, ?, 'FM1', '2026-09-10 08:00:00', '2026-09-10 10:00:00', ?, ?, 'maintenance', '例检', 'active', ?, ?)",
            (
                new_ref(),
                datetime_to_us(datetime(2026, 9, 10, 8)),
                datetime_to_us(datetime(2026, 9, 10, 10)),
                STAMP,
                STAMP,
            ),
        )
        plan_ref = new_ref()
        task_ref = new_ref()
        v1_cand_ref = new_ref()
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point, receipt_ref) "
            "VALUES (1, ?, '2026-09-09T08:00:00', '2026-09-08T12:00:00', 1, 1, 'seed-field-adopt-v1', '调度员', 'tester', "
            "'seed', 'candidate_adoption', ?, 'seed', ?, 'admission_official', '2026-09-08T12:00:00', 0, "
            '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-09T08:00:00', '2026-09-09T13:00:00', 0, ?)",
            (plan_ref, v1_cand_ref, new_ref(), uuid.uuid4().hex),
        )
        b = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='FB1'"
        ).fetchone()
        head = {"batch_ref": b["batch_ref"], "batch_id": b["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            head[c] = b[c]
        ScheduleVersionArchiveRepository(conn).create(1, encode_version_batches([head]), ())
        op_ref = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='61'").fetchone()[
            0
        ]
        ot_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='FT1' AND active=1"
        ).fetchone()[0]
        m_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='FM1' AND active=1"
        ).fetchone()[0]
        o_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='FO1' AND active=1"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "retention_reason, basis_kind, created_at) "
            "VALUES (1, ?, 61, 'FB1_01', ?, '2026-09-09T08:00:00', '2026-09-09T13:00:00', ?, ?, 0, 'FB1', 'urgent', 1, "
            "'车削', ?, '车削', 'internal', 0, 1800000000, 10, 10, 10, 'run_admission', "
            "'FM1', ?, '车床1', 'FO1', ?, '赵工', 'none', 'planned', ?)",
            (
                task_ref,
                op_ref,
                datetime_to_us(datetime(2026, 9, 9, 8)),
                datetime_to_us(datetime(2026, 9, 9, 13)),
                ot_ref,
                m_ref,
                o_ref,
                STAMP,
            ),
        )
        conn.execute(
            "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (1, ?)",
            (json.dumps({op_ref: []}),),
        )
        conn.execute(
            "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (1, ?, '[]')",
            (json.dumps([task_ref]),),
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.commit()
    return path, (plan_ref, task_ref)


def _ref(db_path: Path, kind: str, key: str) -> str:
    with closing(open_test_connection(str(db_path))) as conn:
        return str(
            conn.execute(
                "SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1",
                (kind, key),
            ).fetchone()[0]
        )


def _task_detail(client: Any, task_ref: str, plan_ref: str) -> Dict[str, Any]:
    r = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["task"]


def _expected_summary(task: Dict[str, Any]) -> Dict[str, Any]:
    ex = task["execution"]
    open_pause = ex.get("open_pause")
    return {
        "task_ref": task["task_ref"],
        "execution_state": ex["execution_state"],
        "active_report_count": len(ex["reports"]),
        "known_completed_quantity": ex["known_completed_quantity"],
        "unknown_quantity_count": ex["unknown_record_count"],
        "open_pause_ref": None if open_pause is None else open_pause["pause_ref"],
    }


def test_field_report_create_supplement_correct_void_and_quantity_conservation(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")

    def _batch_codes_by_status(status: str) -> Set[str]:
        r = client.post(f"{API}/entities/batch/query", json={"status": status})
        assert r.status_code == 200, r.get_json()
        return {row["business_code"] for row in r.get_json()["data"]["entities"]}

    # 1) 创建第一条进行中报工（未填结束时间与数量），再补录完工 4 件
    t0 = _task_detail(client, task_ref, plan_ref)
    create_resp = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-rep-create-01",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": None,
                "completed_quantity": None,
                "effective_processing_hours": None,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "开工",
            },
        },
    )
    assert create_resp.status_code == 200, create_resp.get_json()
    t1 = _task_detail(client, task_ref, plan_ref)
    assert t1["execution"]["execution_state"] == "started"
    assert _batch_codes_by_status("processing") == {"FB1"}
    assert _batch_codes_by_status("completed") == set()
    rep1 = t1["execution"]["reports"][0]
    report_ref = rep1["report_ref"]
    supp = client.post(
        f"{EXEC}/reports/{report_ref}/supplement",
        json={
            "request_key": "wb-suite-b-rep-supp-0001",
            "input": {
                "original_revision_ref": rep1["revision_ref"],
                "reason": "补充完工数据",
                "actual_end": "2026-09-09T10:00:00",
                "completed_quantity": 4,
                "effective_processing_hours": 1.8,
            },
        },
    )
    assert supp.status_code == 200, supp.get_json()

    # 2) 更正数量 4 → 6（需填写更正原因），再提交第 2 条分次报工 4 件达到满量 10 件
    t2 = _task_detail(client, task_ref, plan_ref)
    assert t2["execution"]["known_completed_quantity"] == 4
    rep2 = t2["execution"]["reports"][0]
    corr = client.post(
        f"{EXEC}/reports/{report_ref}/correct",
        json={
            "request_key": "wb-suite-b-rep-corr-0001",
            "input": {
                "original_revision_ref": rep2["revision_ref"],
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T10:00:00",
                "completed_quantity": 6,
                "effective_processing_hours": 2.0,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "复核为6件",
                "reason": "清点纠偏",
                "declared_operator": "质检员",
            },
        },
    )
    assert corr.status_code == 200, corr.get_json()
    assert _task_detail(client, task_ref, plan_ref)["execution"]["known_completed_quantity"] == 6

    t3 = _task_detail(client, task_ref, plan_ref)
    rep_b = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-rep-create-02",
            "input": {
                "expected_summary": _expected_summary(t3),
                "actual_start": "2026-09-09T10:30:00",
                "actual_end": "2026-09-09T12:30:00",
                "completed_quantity": 4,
                "effective_processing_hours": 1.8,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "尾批4件",
            },
        },
    )
    assert rep_b.status_code == 200, rep_b.get_json()
    t4 = _task_detail(client, task_ref, plan_ref)
    assert t4["execution"]["known_completed_quantity"] == 10 and t4["execution"]["execution_state"] == "complete"
    assert _batch_codes_by_status("completed") == {"FB1"}
    assert _batch_codes_by_status("processing") == set()
    rep_b_rec = next(r for r in t4["execution"]["reports"] if r["report_ref"] != report_ref)
    rep_b_ref = rep_b_rec["report_ref"]

    # 3) 撤销第 2 条报工（void-preview → void），完工量守恒回退至 6 件
    void_payload = {
        "original_revision_ref": rep_b_rec["revision_ref"],
        "reason": "录重",
        "declared_operator": "调度员",
    }
    vp = client.post(f"{EXEC}/reports/{rep_b_ref}/void-preview", json={"input": void_payload})
    assert vp.status_code == 200, vp.get_json()
    vp_data = vp.get_json()["data"]
    assert vp_data["can_confirm"] is True
    vd = client.post(
        f"{EXEC}/reports/{rep_b_ref}/void",
        json={
            "request_key": "wb-suite-b-rep-void-0001",
            "input": {"preview_ref": vp_data["preview_ref"]},
        },
    )
    assert vd.status_code == 200, vd.get_json()
    t5 = _task_detail(client, task_ref, plan_ref)
    assert t5["execution"]["known_completed_quantity"] == 6 and t5["execution"]["execution_state"] == "partial"


def test_field_progress_estimate_pause_and_report_files_roundtrip(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, task_ref = env
    install_wall_clock(client.application, lambda: datetime(2026, 9, 10, 12))
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    t0 = _task_detail(client, task_ref, plan_ref)
    op_ref = t0["operation_ref"]

    # 先提交一条在制报工，再登记完工预计、暂停与取消暂停
    rep = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-prog-rep-001",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": None,
                "completed_quantity": None,
                "effective_processing_hours": None,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "加工中",
            },
        },
    )
    assert rep.status_code == 200, rep.get_json()

    def _progress_basis() -> Dict[str, Any]:
        cur = _task_detail(client, task_ref, plan_ref)
        return {
            "task_ref": cur["task_ref"],
            "execution_state": cur["execution"]["execution_state"],
            "previous_estimated_finish_at": cur["execution"]["finish_estimate"],
        }

    est = client.post(
        f"{EXEC}/operations/{op_ref}/finish-estimate",
        json={
            "request_key": "wb-suite-b-prog-est-001",
            "input": {**_progress_basis(), "estimated_finish_at": "2027-01-10T16:00:00", "declared_operator": "班组长"},
        },
    )
    assert est.status_code == 200, est.get_json()
    assert _task_detail(client, task_ref, plan_ref)["execution"]["finish_estimate"] == "2027-01-10T16:00:00"

    paused = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "wb-suite-b-prog-pause-01",
            "input": {**_progress_basis(), "reason": "换刀待料", "declared_operator": "班组长"},
        },
    )
    assert paused.status_code == 200, paused.get_json()
    pause_ref = paused.get_json()["data"]["pause_ref"]
    t_paused = _task_detail(client, task_ref, plan_ref)["execution"]
    assert t_paused["open_pause"] is not None and t_paused["open_pause"]["pause_ref"] == pause_ref
    assert t_paused["finish_estimate"] is None
    cancel_p = client.post(
        f"{EXEC}/operations/{op_ref}/pause/cancel",
        json={"request_key": "wb-suite-b-prog-unp-001", "input": {"pause_ref": pause_ref}},
    )
    assert cancel_p.status_code == 200, cancel_p.get_json()
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"] is None

    # 报工模板下载、导出下载与 XLSX 预检往返（用 FM2/FO2 避免与 FM1/FO1 冲突）
    tpl = client.post(f"{EXEC}/files/template", json={})
    assert tpl.status_code == 200 and int(tpl.headers["X-Workbench-Row-Count"]) >= 1
    assert len(tpl.headers["X-Workbench-As-Of"]) == 19
    assert {k.lower() for k in tpl.headers.keys() if k.lower().startswith("x-workbench-")} == {
        "x-workbench-row-count",
        "x-workbench-as-of",
    }
    exp = client.post(f"{EXEC}/files/export", json={})
    assert exp.status_code == 200 and int(exp.headers["X-Workbench-Row-Count"]) >= 1
    assert len(exp.headers["X-Workbench-As-Of"]) == 19
    assert {k.lower() for k in exp.headers.keys() if k.lower().startswith("x-workbench-")} == {
        "x-workbench-row-count",
        "x-workbench-as-of",
    }
    exp_wb = openpyxl.load_workbook(BytesIO(exp.data), read_only=True, data_only=True)
    try:
        summary_rows = [list(r) for r in exp_wb["工序汇总"].iter_rows(values_only=True)]
    finally:
        exp_wb.close()
    assert summary_rows[0] == [
        "批次号",
        "工序",
        "计划应做",
        "累计完成",
        "剩余数量",
        "工序状态",
        "资料完整性",
    ]
    assert summary_rows[1][:2] == ["FB1", "1 车削"]

    rows = decode_reports(tpl.data, parsed_times={})
    assert len(rows) >= 2
    assert any(not str(r["values"]["report_no"]).startswith("BG-T-") for r in rows)
    reserved = next(r["values"] for r in rows if str(r["values"]["report_no"]).startswith("BG-T-"))
    row0 = {"planned_machine_label": None, "planned_operator_label": None, **reserved}
    row0.update(
        actual_start="2026-09-09T11:00:00",
        actual_end="2026-09-09T12:00:00",
        completed_quantity=3,
        effective_processing_hours=1.0,
        machine_label="FM2",
        operator_label="FO2",
        remark="xlsx-import",
    )
    upload_bytes = encode_reports([row0], summaries=(), metadata=())
    fprev = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(upload_bytes), "field.xlsx")},
        content_type="multipart/form-data",
    )
    assert fprev.status_code == 200, fprev.get_json()
    fp = fprev.get_json()["data"]
    assert fp["can_confirm"] is True, fp
    fconf = client.post(
        f"{EXEC}/files/confirm",
        json={
            "request_key": "wb-suite-b-field-xlsx-01",
            "input": {"preview_ref": fp["preview_ref"]},
        },
    )
    assert fconf.status_code == 200, fconf.get_json()
    after_detail = _task_detail(client, task_ref, plan_ref)
    assert after_detail["execution"]["known_completed_quantity"] == 3
    imported_reports = [r for r in after_detail["execution"]["reports"] if r["remark"] == "xlsx-import"]
    assert len(imported_reports) == 1
    assert imported_reports[0]["actual_machine_business_code"] == "FM2"
    assert imported_reports[0]["actual_operator_business_code"] == "FO2"
    assert imported_reports[0]["completed_quantity"] == 3


def test_analytics_and_standard_report_catalog_and_exports(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, task_ref = env
    # 先写入一条完工报工，确保分析与正式复盘报表均有真实数据行
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    t0 = _task_detail(client, task_ref, plan_ref)
    assert (
        client.post(
            f"{EXEC}/tasks/{task_ref}/reports",
            json={
                "request_key": "wb-suite-b-rpt-seed-0001",
                "input": {
                    "expected_summary": _expected_summary(t0),
                    "actual_start": "2026-09-09T08:00:00",
                    "actual_end": "2026-09-09T11:00:00",
                    "completed_quantity": 10,
                    "effective_processing_hours": 3.0,
                    "actual_machine_ref": m1,
                    "actual_operator_ref": o1,
                    "remark": "for-reports",
                },
            },
        ).status_code
        == 200
    )

    # 生产分析及其导出
    ana = client.get(f"{API}/analytics", query_string={"plan_ref": plan_ref})
    assert ana.status_code == 200, ana.get_json()
    ana_snap = {"as_of": ana.get_json()["meta"]["as_of"], "source_stamp": ana.get_json()["meta"]["source_stamp"]}
    ana_exp = client.get(
        f"{API}/analytics/export",
        query_string={"plan_ref": plan_ref, "format": "csv", **ana_snap},
    )
    assert ana_exp.status_code == 200 and len(ana_exp.data) > 10

    # 超期清单拒绝日期窗口参数
    bad_overdue = client.get(
        f"{API}/reports/overdue",
        query_string={"plan_ref": plan_ref, "window_date_from": "2026-09-09", "window_date_to": "2026-09-12"},
    )
    assert bad_overdue.status_code == 400 and bad_overdue.get_json()["error"]["code"] == "invalid_input"

    # 标准报表四类目录（overdue / downtime / utilization / official-review）与导出
    for kind in ("overdue", "downtime", "utilization", "official-review"):
        qs: Dict[str, Any] = {"plan_ref": plan_ref}
        if kind in ("downtime", "utilization"):
            qs.update(window_date_from="2026-09-09", window_date_to="2026-09-12")
        resp = client.get(f"{API}/reports/{kind}", query_string=qs)
        assert resp.status_code == 200, (kind, resp.get_json())
        body = resp.get_json()
        assert body["ok"] is True
        if kind == "downtime":
            rows = body["data"]["rows"]
            assert len(rows) == 1
            assert (
                rows[0]["resource_ref"],
                rows[0]["resource_label"],
                rows[0]["downtime_hours"],
                rows[0]["schedule_overlap_hours"],
            ) == (m1, "FM1 · 车床1", 2.0, 0.0)
        snap = {"as_of": body["meta"]["as_of"], "source_stamp": body["meta"]["source_stamp"]}
        fmt = "xlsx" if kind == "official-review" else "csv"
        exp = client.get(
            f"{API}/reports/{kind}/export",
            query_string={**qs, "format": fmt, **snap},
        )
        assert exp.status_code == 200 and len(exp.data) > 0, (kind, exp.status_code)


def test_piece_summary_and_same_named_resources_in_reports_and_exports(env: Tuple[Any, Path, str, str]) -> None:
    """同名设备在分析/复盘/目录报表中以「编码 · 名称」区分、同类别顿号分隔，且现场报工《工序汇总》按批次与工序汇总。"""
    client, db_path, plan_ref, task_ref = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        # 让两台设备同名“车床”，给 FO1 增加 FM2 授权，再补一个批次 FB2 加入第 1 版正式计划。
        conn.execute("UPDATE Machines SET name='车床' WHERE machine_id IN ('FM1', 'FM2')")
        conn.execute("UPDATE Schedule SET machine_label='车床' WHERE version=1 AND machine_id='FM1'")
        conn.execute(
            "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (13, 'FO1', 'FM2', 'expert', 'no', ?)",
            (STAMP,),
        )
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) "
            "VALUES ('FB2', 'FP1', '端盖', 1, '2026-09-10', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, setup_us, unit_us, created_at) "
            "VALUES (62, 'FB2_01', 'FB2', 1, 'FT1', '车削', 'internal', 'FM2', 'FO2', 0, 1800000000, ?)",
            (STAMP,),
        )
        op1_ref = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='61'").fetchone()[
            0
        ]
        op2_ref = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key='62'").fetchone()[
            0
        ]
        ot_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='FT1' AND active=1"
        ).fetchone()[0]
        m2_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='FM2' AND active=1"
        ).fetchone()[0]
        o2_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='FO2' AND active=1"
        ).fetchone()[0]
        b2 = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='FB2'"
        ).fetchone()
        head2 = {"batch_ref": b2["batch_ref"], "batch_id": b2["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            head2[c] = b2[c]
        ScheduleVersionArchiveRepository(conn).create(1, encode_version_batches([head2]), ())
        task2_ref = new_ref()
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "retention_reason, basis_kind, created_at) "
            "VALUES (1, ?, 62, 'FB2_01', ?, '2026-09-09T13:00:00', '2026-09-09T16:00:00', ?, ?, 0, 'FB2', 'normal', "
            "1, '车削', ?, '车削', 'internal', 0, 1800000000, 1, 1, 1, 'run_admission', "
            "'FM2', ?, '车床', 'FO2', ?, '钱工', 'none', 'planned', ?)",
            (
                task2_ref,
                op2_ref,
                datetime_to_us(datetime(2026, 9, 9, 13)),
                datetime_to_us(datetime(2026, 9, 9, 16)),
                ot_ref,
                m2_ref,
                o2_ref,
                STAMP,
            ),
        )
        conn.execute(
            "UPDATE ScheduleVersionRelations SET predecessor_refs_json=? WHERE version=1",
            (json.dumps({op1_ref: [], op2_ref: []}),),
        )
        conn.commit()

    m1 = _ref(db_path, "machine", "FM1")
    m2 = _ref(db_path, "machine", "FM2")
    o1 = _ref(db_path, "operator", "FO1")
    # 同一道工序分两次在两台同名“车床”(FM1、FM2) 上报工，验证顿号与斜杠分隔
    t0 = _task_detail(client, task_ref, plan_ref)
    r1 = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-same-name-m1",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T09:30:00",
                "completed_quantity": 5,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "FM1半批",
            },
        },
    )
    assert r1.status_code == 200, r1.get_json()
    t1 = _task_detail(client, task_ref, plan_ref)
    r2 = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-same-name-m2",
            "input": {
                "expected_summary": _expected_summary(t1),
                "actual_start": "2026-09-09T10:00:00",
                "actual_end": "2026-09-09T11:30:00",
                "completed_quantity": 5,
                "effective_processing_hours": 1.5,
                "actual_machine_ref": m2,
                "actual_operator_ref": o1,
                "remark": "FM2半批",
            },
        },
    )
    assert r2.status_code == 200, r2.get_json()

    # 1) 报工导出《工序汇总》按批次与工序输出 7 列，覆盖 FB1 与 FB2
    exp_file = client.post(f"{EXEC}/files/export", json={})
    assert exp_file.status_code == 200
    exp_wb = openpyxl.load_workbook(BytesIO(exp_file.data), read_only=True, data_only=True)
    try:
        summary_rows = [list(r) for r in exp_wb["工序汇总"].iter_rows(values_only=True)]
    finally:
        exp_wb.close()
    assert summary_rows[0] == [
        "批次号",
        "工序",
        "计划应做",
        "累计完成",
        "剩余数量",
        "工序状态",
        "资料完整性",
    ]
    by_op = {(r[0], r[1]): r for r in summary_rows[1:]}
    assert ("FB1", "1 车削") in by_op and ("FB2", "1 车削") in by_op

    # 2) 现场分析与正式执行复盘 XLSX：编码 · 名称 + 同类别顿号分隔 + 机/人斜杠分隔
    ana = client.get(f"{API}/analytics", query_string={"plan_ref": plan_ref}).get_json()["data"]
    op1 = next(row for row in ana["rows"] if row["operation_label"] == "FB1_01 / 车削")
    assert op1["machine_label"] == "FM1 · 车床"
    assert op1["actual_machine_label"] == "FM1 · 车床、FM2 · 车床"
    assert op1["actual_operator_label"] == "FO1 · 赵工"

    off = client.get(f"{API}/reports/official-review", query_string={"plan_ref": plan_ref})
    off_xlsx = client.get(
        f"{API}/reports/official-review/export",
        query_string={
            "plan_ref": plan_ref,
            "format": "xlsx",
            "as_of": off.get_json()["meta"]["as_of"],
            "source_stamp": off.get_json()["meta"]["source_stamp"],
        },
    )
    assert off_xlsx.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(off_xlsx.data), read_only=True, data_only=True)
    try:
        ws = wb["计划和现场实际"]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()
    h = rows[0]
    review_by_op = {r[h.index("工序")]: (r[h.index("计划资源")], r[h.index("实际资源")]) for r in rows[1:]}
    assert review_by_op["FB1_01 / 车削"] == ("FM1 · 车床 / FO1 · 赵工", "FM1 · 车床、FM2 · 车床 / FO1 · 赵工")

    # 3) 资源负荷目录 CSV & XLSX：单张明细表与页面、CSV 共用 10 列公开业务行与全角“班表占用率（%）”且无内部版本名/句号分号
    qs = {"plan_ref": plan_ref, "window_date_from": "2026-09-09", "window_date_to": "2026-09-12"}
    util_meta = client.get(f"{API}/reports/utilization", query_string=qs).get_json()["meta"]
    util_basis = {"as_of": util_meta["as_of"], "source_stamp": util_meta["source_stamp"]}
    util_csv = client.get(f"{API}/reports/utilization/export", query_string={**qs, "format": "csv", **util_basis})
    assert util_csv.status_code == 200 and util_csv.headers["X-Workbench-As-Of"] == util_meta["as_of"]
    util_text = util_csv.data.decode("utf-8-sig")
    assert "available_occupancy_v2" not in util_text and "。；" not in util_text
    util_rows = list(csv.DictReader(StringIO(util_text)))
    assert {"FM1 · 车床", "FM2 · 车床"} <= {r["资源"] for r in util_rows}

    util_xlsx = client.get(f"{API}/reports/utilization/export", query_string={**qs, "format": "xlsx", **util_basis})
    assert util_xlsx.status_code == 200 and util_xlsx.headers["X-Workbench-As-Of"] == util_meta["as_of"]
    uwb = openpyxl.load_workbook(BytesIO(util_xlsx.data), read_only=True, data_only=True)
    try:
        assert uwb.sheetnames == ["查询摘要", "资源负荷"]
        u_rows = [list(r) for r in uwb["资源负荷"].iter_rows(values_only=True)]
        all_cells = [str(v) for s in uwb.worksheets for r in s.iter_rows(values_only=True) for v in r if v is not None]
    finally:
        uwb.close()
    u_headers = u_rows[0]
    assert u_headers == [
        "资源",
        "类型",
        "班表内占用（小时）",
        "计划任务数",
        "可用工时（小时）",
        "班表占用率（%）",
        "累计负荷（小时）",
        "重叠负荷（小时）",
        "班表外占用（小时）",
        "计算说明",
    ]
    assert [row[0] for row in u_rows[1:]] == [row["资源"] for row in util_rows]
    assert all("available_occupancy_v2" not in text and "。；" not in text for text in all_cells)


def test_w1a_field_report_files_template_rows_history_and_rejection_rules(env: Tuple[Any, Path, str, str]) -> None:
    """W1A 闭环 3：分次报工模板 new_rows_per_operation（待补原单+N条预配号新行、非法值/5000行边界、历史计划409禁下模板但可导出且旧有效模板可跨版回导）、
    0件工时行与满件行交换行序一致、全待核对行同号拦截、空单号/篡改单号/跨工序预配号/Excel日期格式编号格拦截。"""
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")

    # 1) 参数边界校验
    for bad_n in (0, 21, -1, "2", True):
        r_bad = client.post(f"{EXEC}/files/template", json={"new_rows_per_operation": bad_n})
        assert r_bad.status_code == 400 and r_bad.get_json()["error"]["code"] == "invalid_input", (
            bad_n,
            r_bad.get_json(),
        )
    r_exp_bad = client.post(f"{EXEC}/files/export", json={"new_rows_per_operation": 2})
    assert r_exp_bad.status_code == 400 and r_exp_bad.get_json()["error"]["code"] == "invalid_input"

    # 2) C01：先在尚未创建任何不完整原单的干净工序上下载 new_rows_per_operation=2 模板，
    # 验证“0 件完整工时行 + 10 件完整报工行”正反两种顺序预检完全一致
    tpl_clean = client.post(f"{EXEC}/files/template", json={"new_rows_per_operation": 2})
    assert tpl_clean.status_code == 200
    clean_reserved = [r["values"] for r in decode_reports(tpl_clean.data, parsed_times={})]
    assert len(clean_reserved) == 2 and all(str(r["report_no"]).startswith("BG-T-") for r in clean_reserved)
    zero_qty_row = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **clean_reserved[0],
        "actual_start": "2026-09-09T09:00:00",
        "actual_end": "2026-09-09T09:30:00",
        "completed_quantity": 0,
        "effective_processing_hours": 0.5,
        "machine_label": "FM2",
        "operator_label": "FO2",
        "remark": "零件试切",
    }
    full_qty_row = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **clean_reserved[1],
        "actual_start": "2026-09-09T10:00:00",
        "actual_end": "2026-09-09T11:30:00",
        "completed_quantity": 10,
        "effective_processing_hours": 1.5,
        "machine_label": "FM2",
        "operator_label": "FO2",
        "remark": "满件加工",
    }
    p_ab = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([zero_qty_row, full_qty_row], summaries=(), metadata=())), "ab.xlsx")},
        content_type="multipart/form-data",
    ).get_json()["data"]
    p_ba = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([full_qty_row, zero_qty_row], summaries=(), metadata=())), "ba.xlsx")},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert p_ab["can_confirm"] is True and p_ba["can_confirm"] is True
    assert p_ab["summary"]["changed"] == p_ba["summary"]["changed"] == 2

    # 3) 再造 1 条待补原单，传 new_rows_per_operation=2 下载模板：输出 1 条待补原单 + 2 条 BG-T- 预配新行
    t0 = _task_detail(client, task_ref, plan_ref)
    assert (
        client.post(
            f"{EXEC}/tasks/{task_ref}/reports",
            json={
                "request_key": "wb-w1a-tpl-open-01",
                "input": {
                    "expected_summary": _expected_summary(t0),
                    "actual_start": "2026-09-09T08:00:00",
                    "actual_machine_ref": m1,
                    "actual_operator_ref": o1,
                    "remark": "待补原单",
                },
            },
        ).status_code
        == 200
    )
    tpl2 = client.post(f"{EXEC}/files/template", json={"new_rows_per_operation": 2})
    assert tpl2.status_code == 200
    decoded = [r["values"] for r in decode_reports(tpl2.data, parsed_times={})]
    assert len(decoded) == 3
    existing_rows = [r for r in decoded if not str(r["report_no"]).startswith("BG-T-")]
    reserved_rows = [r for r in decoded if str(r["report_no"]).startswith("BG-T-")]
    assert len(existing_rows) == 1 and len(reserved_rows) == 2
    assert len({r["report_no"] for r in reserved_rows}) == 2

    # 4) M02：全待核对行同号第 2 行报错（第 2 行只补人机、第 3 行同号补数量）
    dup_pending_1 = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **reserved_rows[0],
        "machine_label": "FM2",
        "operator_label": "FO2",
    }
    dup_pending_2 = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **reserved_rows[0],
        "completed_quantity": 2,
    }
    p_dup = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([dup_pending_1, dup_pending_2], summaries=(), metadata=())), "dup.xlsx")},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert p_dup["can_confirm"] is False
    assert p_dup["rows"][1]["result"] == "rejected"
    assert any("2" in err["message"] for err in p_dup["rows"][1]["errors"])

    # 5) 空单号 / 篡改单号（含前后空格）/ 跨工序预配号 / Excel 日期格式编号格拦截
    from core.models.workbench_field_report_file import allocate_template_report_no

    other_op_token = allocate_template_report_no(new_ref())
    for label, bad_no in (
        ("empty", None),
        ("padded", " " + reserved_rows[0]["report_no"] + " "),
        ("forged", "BG-T-" + "0" * 20 + "-" + "1" * 16),
        ("cross-op", other_op_token),
    ):
        bad_row = {**full_qty_row, "report_no": bad_no}
        pr = client.post(
            f"{EXEC}/files/preview",
            data={"file": (BytesIO(encode_reports([bad_row], summaries=(), metadata=())), f"{label}.xlsx")},
            content_type="multipart/form-data",
        ).get_json()["data"]
        assert pr["can_confirm"] is False, (label, pr)
        assert pr["rows"][0]["result"] == "rejected", (label, pr)

    # 午夜整序列日期格写入实际人员列拦截：即使库内存在编码等于该 Excel 整数序列号的有效人员，仍须在 operator_label 拒绝
    serial_code = str((date(2026, 9, 9) - date(1899, 12, 30)).days)
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
            "VALUES (?, '日期编号员工', 'active', 1, '', ?, ?)",
            (serial_code, STAMP, STAMP),
        )
        conn.execute(
            "INSERT INTO OperatorMachine(operator_id, machine_id, skill_level, is_primary, created_at) "
            "VALUES (?, 'FM2', 'expert', 'yes', ?)",
            (serial_code, STAMP),
        )
        conn.commit()
    serial_row = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **reserved_rows[0],
        "actual_start": "2026-09-09T10:00:00",
        "actual_end": "2026-09-09T11:30:00",
        "completed_quantity": 4,
        "effective_processing_hours": 1.5,
        "machine_label": "FM2",
        "operator_label": serial_code,
        "remark": "纯数字工号正常放行",
    }
    pr_text_code = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([serial_row], summaries=(), metadata=())), "text-serial-code.xlsx")},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert pr_text_code["can_confirm"] is True, pr_text_code

    date_bytes = encode_reports([serial_row], summaries=(), metadata=())
    wb_date = openpyxl.load_workbook(BytesIO(date_bytes))
    ws_date = wb_date.active
    headers_date = [cell.value for cell in ws_date[1]]
    col_op = headers_date.index("实际人员") + 1
    ws_date.cell(row=2, column=col_op, value=datetime(2026, 9, 9, 0, 0, 0))
    date_buf = BytesIO()
    wb_date.save(date_buf)
    wb_date.close()
    pr_date = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(date_buf.getvalue()), "date-operator-code.xlsx")},
        content_type="multipart/form-data",
    ).get_json()["data"]
    assert pr_date["can_confirm"] is False and pr_date["rows"][0]["result"] == "rejected"
    assert any(
        err.get("field") == "operator_label" and err["message"] == "编号请填文字或整数。"
        for err in pr_date["rows"][0]["errors"]
    ), pr_date["rows"][0]["errors"]

    # 6) 历史计划 409 禁下模板但保留导出，且 v1 有效模板可跨版回导至 v2；并验证 5000 行上限边界
    v2_plan_ref = new_ref()
    v2_task_ref = new_ref()
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        v2_cand_ref = new_ref()
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point, receipt_ref) "
            "VALUES (2, ?, '2026-09-09T08:00:00', '2026-09-08T13:00:00', 1, 1, 'seed-field-adopt-v2', '调度员', 'tester', "
            "'seed-v2', 'candidate_adoption', ?, 'seed-v2', ?, 'admission_official', '2026-09-08T13:00:00', 0, "
            '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-09T08:00:00', '2026-09-09T13:00:00', 0, ?)",
            (v2_plan_ref, v2_cand_ref, new_ref(), uuid.uuid4().hex),
        )
        b1 = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='FB1'"
        ).fetchone()
        head1 = {"batch_ref": b1["batch_ref"], "batch_id": b1["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            head1[c] = b1[c]
        ScheduleVersionArchiveRepository(conn).create(2, encode_version_batches([head1]), ())
        s1 = conn.execute("SELECT * FROM Schedule WHERE version=1 AND op_id=61").fetchone()
        open_report_ref = conn.execute(
            "SELECT report_ref FROM WorkbenchProductionReports WHERE operation_ref=? AND voided=0",
            (s1["operation_ref"],),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "retention_reason, basis_kind, continuation_report_ref, created_at) "
            "VALUES (2, ?, 61, 'FB1_01', ?, '2026-09-09T08:00:00', '2026-09-09T13:00:00', ?, ?, 0, 'FB1', 'urgent', 1, "
            "'车削', ?, '车削', 'internal', 0, 1800000000, 10, 10, 10, 'run_admission', "
            "'FM1', ?, '车床1', 'FO1', ?, '赵工', 'wip_continuation', 'planned', ?, ?)",
            (
                v2_task_ref,
                s1["operation_ref"],
                s1["start_us"],
                s1["end_us"],
                s1["op_type_ref"],
                s1["machine_ref"],
                s1["operator_ref"],
                open_report_ref,
                STAMP,
            ),
        )
        conn.execute(
            "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (2, ?)",
            (json.dumps({s1["operation_ref"]: []}),),
        )
        conn.execute(
            "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (2, ?, '[]')",
            (json.dumps([v2_task_ref]),),
        )
        conn.commit()

    hist_tpl = client.post(f"{EXEC}/files/template", json={"plan_ref": plan_ref})
    assert hist_tpl.status_code == 409 and hist_tpl.get_json()["error"]["code"] == "plan_not_writable"
    hist_exp = client.post(f"{EXEC}/files/export", json={"plan_ref": plan_ref})
    assert hist_exp.status_code == 200

    # 已有 v2 续占开放原单：HTTP supplement 误补 08:00 与开工相同 → correct 更正为 10:00 正常放行
    v2_open = _task_detail(client, v2_task_ref, v2_plan_ref)["execution"]["reports"][0]
    mis_supp = client.post(
        f"{EXEC}/reports/{v2_open['report_ref']}/supplement",
        json={
            "request_key": "wb-w1a-wip-eq-supp-01",
            "input": {
                "original_revision_ref": v2_open["revision_ref"],
                "actual_end": "2026-09-09T08:00:00",
                "completed_quantity": 4,
                "reason": "误补同开工时刻",
            },
        },
    )
    assert mis_supp.status_code == 200, mis_supp.get_json()
    v2_after_supp = _task_detail(client, v2_task_ref, v2_plan_ref)["execution"]["reports"][0]
    corr_open = client.post(
        f"{EXEC}/reports/{v2_open['report_ref']}/correct",
        json={
            "request_key": "wb-w1a-wip-eq-corr-01",
            "input": {
                "original_revision_ref": v2_after_supp["revision_ref"],
                "actual_end": "2026-09-09T10:00:00",
                "reason": "修正误补完工时刻",
                "declared_operator": "班长",
            },
        },
    )
    assert corr_open.status_code == 200, corr_open.get_json()
    assert (
        _task_detail(client, v2_task_ref, v2_plan_ref)["execution"]["reports"][0]["actual_end"] == "2026-09-09T10:00:00"
    )

    # v1 阶段下载的有效预配模板可跨版回导至当前正式计划 v2
    cross_row = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **reserved_rows[0],
        "actual_start": "2026-09-09T11:00:00",
        "actual_end": "2026-09-09T12:00:00",
        "completed_quantity": 3,
        "effective_processing_hours": 1.0,
        "machine_label": "FM2",
        "operator_label": "FO2",
        "remark": "v1模板跨版回导v2",
    }
    cross_prev = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([cross_row], summaries=(), metadata=())), "cross-v1-to-v2.xlsx")},
        content_type="multipart/form-data",
    )
    assert cross_prev.status_code == 200, cross_prev.get_json()
    cp = cross_prev.get_json()["data"]
    assert cp["can_confirm"] is True, cp
    cross_conf = client.post(
        f"{EXEC}/files/confirm",
        json={
            "request_key": "wb-w1a-cross-v1-v2-01",
            "input": {"preview_ref": cp["preview_ref"]},
        },
    )
    assert cross_conf.status_code == 200, cross_conf.get_json()
    v2_after = _task_detail(client, v2_task_ref, v2_plan_ref)
    assert any(r["remark"] == "v1模板跨版回导v2" for r in v2_after["execution"]["reports"])

    # 7) 5000 行上限边界：250 道工序 * 20 行 + 1 条待补原单 = 5001 > 5000 被拒绝
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        s2 = conn.execute("SELECT * FROM Schedule WHERE version=2 AND op_id=61").fetchone()
        for seq_idx in range(2, 251):
            op_id = 1000 + seq_idx
            conn.execute(
                "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_id, op_type_name, source, "
                "machine_id, operator_id, setup_us, unit_us, created_at) "
                "VALUES (?, ?, 'FB1', ?, 'FT1', '车削', 'internal', 'FM1', 'FO1', 0, 1800000000, ?)",
                (op_id, f"FB1_{seq_idx:03d}", seq_idx, STAMP),
            )
            op_ref_i = conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
                "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
                "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
                "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
                "retention_reason, basis_kind, created_at) "
                "VALUES (2, ?, ?, ?, ?, '2026-09-09T08:00:00', '2026-09-09T13:00:00', ?, ?, 0, 'FB1', 'urgent', ?, "
                "'车削', ?, '车削', 'internal', 0, 1800000000, 10, 10, 10, 'run_admission', "
                "'FM1', ?, '车床1', 'FO1', ?, '赵工', 'none', 'planned', ?)",
                (
                    new_ref(),
                    op_id,
                    f"FB1_{seq_idx:03d}",
                    op_ref_i,
                    s2["start_us"],
                    s2["end_us"],
                    seq_idx,
                    s2["op_type_ref"],
                    s2["machine_ref"],
                    s2["operator_ref"],
                    STAMP,
                ),
            )
        conn.commit()
    over_5000 = client.post(
        f"{EXEC}/files/template",
        json={"plan_ref": v2_plan_ref, "new_rows_per_operation": 20},
    )
    assert over_5000.status_code == 422 and over_5000.get_json()["error"]["code"] == "invalid_input"


def test_w1a_progress_and_report_concurrent_stale_write_and_idempotent_replay(env: Tuple[Any, Path, str, str]) -> None:
    """W1A 闭环 4：set_finish_estimate / register_pause / 单条报工写票双页签并发 409 stale_write 防覆盖，
    以及原 request_key 重放幂等返回原回执。"""
    client, db_path, plan_ref, task_ref = env
    install_wall_clock(client.application, lambda: datetime(2026, 9, 10, 12))
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    t0 = _task_detail(client, task_ref, plan_ref)
    op_ref = t0["operation_ref"]

    # 先开启一条在制报工
    assert (
        client.post(
            f"{EXEC}/tasks/{task_ref}/reports",
            json={
                "request_key": "wb-w1a-conc-seed-01",
                "input": {
                    "expected_summary": _expected_summary(t0),
                    "actual_start": "2026-09-09T08:00:00",
                    "actual_machine_ref": m1,
                    "actual_operator_ref": o1,
                    "remark": "在制并发基准",
                },
            },
        ).status_code
        == 200
    )

    # 页签 A 与页签 B 同时读取同一初始基线与报工实绩基线
    tab_a = _task_detail(client, task_ref, plan_ref)
    tab_b = _task_detail(client, task_ref, plan_ref)
    tab_a_basis = {
        "task_ref": tab_a["task_ref"],
        "execution_state": tab_a["execution"]["execution_state"],
        "previous_estimated_finish_at": tab_a["execution"]["finish_estimate"],
    }
    stale_basis = {
        "task_ref": tab_b["task_ref"],
        "execution_state": tab_b["execution"]["execution_state"],
        "previous_estimated_finish_at": tab_b["execution"]["finish_estimate"],
    }
    stale_report_summary = _expected_summary(tab_b)
    assert tab_a_basis == stale_basis and stale_basis["previous_estimated_finish_at"] is None

    # 1) 页签 A 提交预计完工成功
    eta_payload = {
        "request_key": "wb-w1a-conc-eta-a1",
        "input": {**tab_a_basis, "estimated_finish_at": "2027-01-10T18:00:00", "declared_operator": "班长A"},
    }
    eta_first = client.post(f"{EXEC}/operations/{op_ref}/finish-estimate", json=eta_payload)
    assert eta_first.status_code == 200 and eta_first.get_json()["result"] == "committed"

    # 2) 页签 B 持旧基线提交预计完工 / 暂停，均被 409 stale_write 拦截
    stale_eta = client.post(
        f"{EXEC}/operations/{op_ref}/finish-estimate",
        json={
            "request_key": "wb-w1a-conc-eta-b1",
            "input": {**stale_basis, "estimated_finish_at": "2027-01-10T19:00:00", "declared_operator": "班长B"},
        },
    )
    assert stale_eta.status_code == 409 and stale_eta.get_json()["error"]["code"] == "stale_write"

    stale_pause = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "wb-w1a-conc-pause-b1",
            "input": {**stale_basis, "reason": "旧草稿覆盖新预计", "declared_operator": "班长B"},
        },
    )
    assert stale_pause.status_code == 409 and stale_pause.get_json()["error"]["code"] == "stale_write"

    # 3) 刷新最新基线提交登记暂停成功；暂停落地后，页签 B 持暂停前的旧实绩基线提交报工必被 409 stale_write 拦截
    fresh = _task_detail(client, task_ref, plan_ref)
    assert fresh["execution"]["finish_estimate"] == "2027-01-10T18:00:00"
    pause_payload = {
        "request_key": "wb-w1a-conc-pause-fresh-01",
        "input": {
            "task_ref": fresh["task_ref"],
            "execution_state": fresh["execution"]["execution_state"],
            "previous_estimated_finish_at": fresh["execution"]["finish_estimate"],
            "reason": "刷新后登记暂停",
            "declared_operator": "班长B",
        },
    }
    p_first = client.post(f"{EXEC}/operations/{op_ref}/pause", json=pause_payload)
    assert p_first.status_code == 200 and p_first.get_json()["result"] == "committed"

    stale_report = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-w1a-conc-rep-b1",
            "input": {
                "expected_summary": stale_report_summary,
                "actual_start": "2026-09-09T09:00:00",
                "actual_end": "2026-09-09T10:00:00",
                "completed_quantity": 2,
                "effective_processing_hours": 1.0,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "旧基线报工",
            },
        },
    )
    assert stale_report.status_code == 409 and stale_report.get_json()["error"]["code"] == "stale_write"


def test_b2b_e15_cancel_pause_reopens_prior_and_handles_clock_rollback(env: Tuple[Any, Path, str, str]) -> None:
    """E15：校时回拨后撤销复工报工仍保留暂停 B，取消 B 恢复 A，再取消 A 清空暂停；开放暂停与批次钉死双向互斥。"""
    client, db_path, plan_ref, task_ref = env
    clock_now = [datetime(2026, 9, 9, 9, 0, 0)]
    install_wall_clock(client.application, lambda: clock_now[0])
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    batch_ref = _ref(db_path, "batch", "FB1")
    t0 = _task_detail(client, task_ref, plan_ref)
    op_ref = t0["operation_ref"]

    # R1 部分报工 (08:00-08:30, 2件)
    r1 = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "b2b-e15-r1-00000001",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T08:30:00",
                "completed_quantity": 2,
                "effective_processing_hours": 0.5,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "R1部分报工",
            },
        },
    )
    assert r1.status_code == 200, r1.get_json()

    def _basis() -> Dict[str, Any]:
        cur = _task_detail(client, task_ref, plan_ref)
        return {
            "task_ref": cur["task_ref"],
            "execution_state": cur["execution"]["execution_state"],
            "previous_estimated_finish_at": cur["execution"]["finish_estimate"],
        }

    # 暂停 A @ 09:00
    clock_now[0] = datetime(2026, 9, 9, 9, 0, 0)
    pause_a_resp = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "b2b-e15-pause-a-0001",
            "input": {**_basis(), "reason": "暂停A-等夹具", "declared_operator": "班长"},
        },
    )
    assert pause_a_resp.status_code == 200, pause_a_resp.get_json()
    pause_a_ref = pause_a_resp.get_json()["data"]["pause_ref"]

    # R2 复工报工 @ 10:00（关闭暂停 A 为 resumed）
    clock_now[0] = datetime(2026, 9, 9, 10, 30, 0)
    t_a = _task_detail(client, task_ref, plan_ref)
    r2_resp = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "b2b-e15-r2-00000001",
            "input": {
                "expected_summary": _expected_summary(t_a),
                "actual_start": "2026-09-09T10:00:00",
                "completed_quantity": 2,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "R2复工",
            },
        },
    )
    assert r2_resp.status_code == 200, r2_resp.get_json()
    r2_data = r2_resp.get_json()["data"]
    r2_row = r2_data["rows"][0] if "rows" in r2_data else r2_data
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"] is None

    # 暂停 B @ 08:50（模拟 Win7 校时回拨，paused_at 早于暂停 A 的 09:00）
    clock_now[0] = datetime(2026, 9, 9, 8, 50, 0)
    pause_b_resp = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "b2b-e15-pause-b-0001",
            "input": {**_basis(), "reason": "暂停B-校时回拨", "declared_operator": "班长"},
        },
    )
    assert pause_b_resp.status_code == 200, pause_b_resp.get_json()
    pause_b_ref = pause_b_resp.get_json()["data"]["pause_ref"]
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"]["pause_ref"] == pause_b_ref

    # 撤销 R2（按 rowid DESC 识别最新暂停 B，不误取暂停 A 撞唯一索引 500）
    clock_now[0] = datetime(2026, 9, 9, 11, 30, 0)
    void_in = {
        "original_revision_ref": r2_row["revision_ref"],
        "reason": "撤销R2复工",
        "declared_operator": "班长",
    }
    vp = client.post(f"{EXEC}/reports/{r2_row['report_ref']}/void-preview", json={"input": void_in})
    assert vp.status_code == 200 and vp.get_json()["data"]["can_confirm"] is True
    vd = client.post(
        f"{EXEC}/reports/{r2_row['report_ref']}/void",
        json={
            "request_key": "b2b-e15-void-r2-0001",
            "input": {"preview_ref": vp.get_json()["data"]["preview_ref"]},
        },
    )
    assert vd.status_code == 200, vd.get_json()
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"]["pause_ref"] == pause_b_ref

    # 正规入口双向互斥 1：暂停 B 开放期间，尝试钉死 FB1 必被 409 constraint_conflict (operation_paused) 拒绝
    pin_blocked = client.post(
        f"{API}/entities/batch/{batch_ref}/pin",
        json={"request_key": "b2b-e15-pin-while-paused-01", "input": {"pinned": True}},
    )
    assert pin_blocked.status_code == 409, pin_blocked.get_json()
    pin_err = pin_blocked.get_json()["error"]
    assert pin_err["code"] == "constraint_conflict"
    assert any(c["code"] == "operation_paused" for c in pin_err["conflicts"])
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"]["pause_ref"] == pause_b_ref

    # 取消暂停 B：自动重开暂停 A；再次取消暂停 A 后彻底清空
    cancel_b = client.post(
        f"{EXEC}/operations/{op_ref}/pause/cancel",
        json={"request_key": "b2b-e15-cancel-b-ok-0001", "input": {"pause_ref": pause_b_ref}},
    )
    assert cancel_b.status_code == 200, cancel_b.get_json()
    reopened = _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"]
    assert reopened is not None and reopened["pause_ref"] == pause_a_ref

    cancel_a = client.post(
        f"{EXEC}/operations/{op_ref}/pause/cancel",
        json={"request_key": "b2b-e15-cancel-a-ok-0001", "input": {"pause_ref": pause_a_ref}},
    )
    assert cancel_a.status_code == 200, cancel_a.get_json()
    assert _task_detail(client, task_ref, plan_ref)["execution"]["open_pause"] is None

    # 正规入口双向互斥 2：无开放暂停后正常钉死 FB1，已钉死状态下登记暂停必被 409 constraint_conflict 拒绝
    pin_ok = client.post(
        f"{API}/entities/batch/{batch_ref}/pin",
        json={"request_key": "b2b-e15-pin-ok-00000001", "input": {"pinned": True}},
    )
    assert pin_ok.status_code == 200 and pin_ok.get_json()["result"] == "committed", pin_ok.get_json()
    pause_blocked = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "b2b-e15-pause-while-pinned-01",
            "input": {**_basis(), "reason": "钉死态尝试暂停", "declared_operator": "班长"},
        },
    )
    assert pause_blocked.status_code == 409 and pause_blocked.get_json()["error"]["code"] == "constraint_conflict"
    unpin_ok = client.post(
        f"{API}/entities/batch/{batch_ref}/pin",
        json={"request_key": "b2b-e15-unpin-ok-0000001", "input": {"pinned": False}},
    )
    assert unpin_ok.status_code == 200 and unpin_ok.get_json()["result"] == "committed", unpin_ok.get_json()


def test_b2b_a09_filtered_out_and_withdrawn_exists_in_plan_and_e11_capabilities(
    env: Tuple[Any, Path, str, str],
) -> None:
    """A09 + E11：筛出任务返 exists_in_plan=True 与 409 task_filtered_out；已撤出批次返 exists_in_plan=False 与 404；
    完整报工禁签 supplement，满件完工禁签 create。"""
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")

    # 先提交一条满件完整报工（含备注），令任务从 unreported 变为 complete
    t0 = _task_detail(client, task_ref, plan_ref)
    rep = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "b2b-a09-complete-01",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T11:00:00",
                "completed_quantity": 10,
                "effective_processing_hours": 3.0,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "满件完整备注",
            },
        },
    )
    assert rep.status_code == 200, rep.get_json()

    # E11：完整报工禁签 supplement，满件完工禁签 create
    done_detail = _task_detail(client, task_ref, plan_ref)["execution"]
    assert done_detail["capabilities"]["create"] is False
    assert any(r["code"] == "operation_complete" for r in done_detail["blocked_reasons"])
    rep_item = done_detail["reports"][0]
    assert rep_item["capabilities"]["supplement"] is False
    assert any(r["code"] == "nothing_to_supplement" for r in rep_item["blocked_reasons"])

    # A09：在 unreported 筛选下，任务被筛出但仍在当前计划 → exists_in_plan=True + detail 409 task_filtered_out
    page_filtered = client.post(
        f"{EXEC}/tasks",
        json={"plan_ref": plan_ref, "state": "unreported", "check_task_ref": task_ref},
    )
    assert page_filtered.status_code == 200, page_filtered.get_json()
    assert page_filtered.get_json()["data"]["checked_task"] == {
        "task_ref": task_ref,
        "in_scope": False,
        "exists_in_plan": True,
    }
    detail_filtered = client.post(
        f"{EXEC}/tasks/{task_ref}",
        json={"plan_ref": plan_ref, "state": "unreported"},
    )
    assert detail_filtered.status_code == 409
    assert detail_filtered.get_json()["error"]["code"] == "task_filtered_out"

    # A09 防撤出批次误判：新建独立未报工任务并走真实批次撤出 API，随后核验 exists_in_plan=False 且 detail 返 404
    from tests.workbench.wb_catalog_support import insert_schedule_row

    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute(
            "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
            "remark, pinned, created_at, updated_at) "
            "VALUES ('FB-WD', 'FP1', '端盖', 5, '2026-09-12', 'normal', 'yes', '', 0, ?, ?)",
            (STAMP, STAMP),
        )
        wd_op_id = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, setup_us, unit_us, created_at) "
            "VALUES ('FB-WD_01', 'FB-WD', 1, 'FT1', '车削', 'internal', 'FM2', 'FO2', 0, 1800000000, ?)",
            (STAMP,),
        ).lastrowid
        assert wd_op_id is not None
        wd_task_ref = insert_schedule_row(
            conn,
            1,
            wd_op_id,
            "2026-09-09T13:00:00",
            "2026-09-09T15:30:00",
            machine_id="FM2",
            operator_id="FO2",
        )
        conn.commit()
    wd_batch_ref = _ref(db_path, "batch", "FB-WD")
    before_wd_page = client.post(
        f"{EXEC}/tasks",
        json={"plan_ref": plan_ref, "check_task_ref": wd_task_ref},
    )
    assert before_wd_page.status_code == 200 and before_wd_page.get_json()["data"]["checked_task"] == {
        "task_ref": wd_task_ref,
        "in_scope": True,
        "exists_in_plan": True,
    }
    wd_detail = client.get(f"{API}/entities/batch/{wd_batch_ref}")
    assert wd_detail.status_code == 200, wd_detail.get_json()
    wd_data = wd_detail.get_json()["data"]
    wd_resp = client.post(
        f"{API}/entities/batch/{wd_batch_ref}/withdraw",
        json={
            "request_key": "b2b-a09-withdraw-api-01",
            "input": {
                "expected_batch_revision": wd_data["revision"],
                "expected_plan_version": wd_data["plan_membership"]["version"],
                "declared_operator": "调度员",
                "reason": "独立未报工批次正常撤出",
            },
        },
    )
    assert wd_resp.status_code == 200 and wd_resp.get_json()["result"] == "committed", wd_resp.get_json()

    page_withdrawn = client.post(
        f"{EXEC}/tasks",
        json={"plan_ref": plan_ref, "check_task_ref": wd_task_ref},
    )
    assert page_withdrawn.status_code == 200, page_withdrawn.get_json()
    assert page_withdrawn.get_json()["data"]["checked_task"] == {
        "task_ref": wd_task_ref,
        "in_scope": False,
        "exists_in_plan": False,
    }
    detail_withdrawn = client.post(f"{EXEC}/tasks/{wd_task_ref}", json={"plan_ref": plan_ref})
    assert detail_withdrawn.status_code == 404
    assert detail_withdrawn.get_json()["error"]["code"] == "entity_not_found"


def test_b3_a04_field_source_stamp_alignment_filtered_out_history_and_no_plan(
    env: Tuple[Any, Path, str, str],
) -> None:
    """A04 + N01：现场列表/详情同屏 12 键/5 键 source_stamp 对齐、unreported 下 409 task_filtered_out 重读与定位、
    历史版 5 键、B4 下载拒绝伪 source_stamp、导入确认遇变化 409 stale_write。"""
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")

    # 1) 无筛选初读：列表与详情共享同一 12 键 source_stamp
    list0 = client.post(f"{EXEC}/tasks", json={"plan_ref": plan_ref})
    detail0 = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref})
    assert list0.status_code == 200 and detail0.status_code == 200
    s0 = list0.get_json()["meta"]["source_stamp"]
    assert detail0.get_json()["meta"]["source_stamp"] == s0
    assert len(s0.split(",")) == 12

    # 预检一份导入文件，随后写入新报工，确认导入预检状态绑定真实变更拦截 409 stale_write
    tpl = client.post(f"{EXEC}/files/template", json={})
    assert tpl.status_code == 200
    reserved = next(
        r["values"]
        for r in decode_reports(tpl.data, parsed_times={})
        if str(r["values"]["report_no"]).startswith("BG-T-")
    )
    upload_row = {
        "planned_machine_label": "FM1",
        "planned_operator_label": "FO1",
        **reserved,
        "actual_start": "2026-09-09T11:00:00",
        "actual_end": "2026-09-09T12:00:00",
        "completed_quantity": 2,
        "effective_processing_hours": 1.0,
        "machine_label": "FM2",
        "operator_label": "FO2",
        "remark": "stale-import-check",
    }
    prev_resp = client.post(
        f"{EXEC}/files/preview",
        data={"file": (BytesIO(encode_reports([upload_row], summaries=(), metadata=())), "stale-check.xlsx")},
        content_type="multipart/form-data",
    )
    assert prev_resp.status_code == 200 and prev_resp.get_json()["data"]["can_confirm"] is True
    prev_data = prev_resp.get_json()["data"]

    # B4 下载不接受伪可选 source_stamp
    bad_exp = client.post(f"{EXEC}/files/export", json={"source_stamp": s0})
    assert bad_exp.status_code == 400 and bad_exp.get_json()["error"]["code"] == "invalid_input"

    # 2) 外部提交 4/10 部分报工：无筛选详情戳推进并与重读列表同戳对齐，且导入确认被 409 stale_write 拦截
    t0 = detail0.get_json()["data"]["task"]
    rep = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "b3-a04-partial-4-0001",
            "input": {
                "expected_summary": _expected_summary(t0),
                "actual_start": "2026-09-09T08:00:00",
                "actual_end": "2026-09-09T10:00:00",
                "completed_quantity": 4,
                "effective_processing_hours": 1.8,
                "actual_machine_ref": m1,
                "actual_operator_ref": o1,
                "remark": "外部报4件",
            },
        },
    )
    assert rep.status_code == 200, rep.get_json()
    created_report_ref = rep.get_json()["data"]["rows"][0]["report_ref"]

    stale_confirm = client.post(
        f"{EXEC}/files/confirm",
        json={
            "request_key": "b3-a04-stale-import-01",
            "input": {"preview_ref": prev_data["preview_ref"]},
        },
    )
    assert stale_confirm.status_code == 409 and stale_confirm.get_json()["error"]["code"] == "stale_write"

    detail1 = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref})
    assert detail1.status_code == 200
    s1 = detail1.get_json()["meta"]["source_stamp"]
    assert s1 != s0 and len(s1.split(",")) == 12
    assert detail1.get_json()["data"]["task"]["execution"]["known_completed_quantity"] == 4

    list1 = client.post(f"{EXEC}/tasks", json={"plan_ref": plan_ref, "check_task_ref": task_ref})
    assert list1.status_code == 200
    list1_body = list1.get_json()
    assert list1_body["meta"]["source_stamp"] == s1
    assert list1_body["data"]["checked_task"] == {"task_ref": task_ref, "in_scope": True, "exists_in_plan": True}
    assert list1_body["data"]["tasks"][0]["execution"]["known_completed_quantity"] == 4

    # 3) unreported 筛选下详情返回 409 task_filtered_out，宿主 check_task_ref 判出范围后清除筛选定位回同戳详情
    detail_filtered = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref, "state": "unreported"})
    assert detail_filtered.status_code == 409 and detail_filtered.get_json()["error"]["code"] == "task_filtered_out"
    list_filtered = client.post(
        f"{EXEC}/tasks", json={"plan_ref": plan_ref, "state": "unreported", "check_task_ref": task_ref}
    )
    assert list_filtered.status_code == 200
    lf_body = list_filtered.get_json()
    assert lf_body["meta"]["source_stamp"] == s1
    assert lf_body["data"]["tasks"] == []
    assert lf_body["data"]["checked_task"] == {"task_ref": task_ref, "in_scope": False, "exists_in_plan": True}
    located = client.post(f"{EXEC}/tasks", json={"plan_ref": plan_ref, "check_task_ref": task_ref})
    assert located.status_code == 200 and located.get_json()["meta"]["source_stamp"] == s1
    located_detail = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref})
    assert located_detail.status_code == 200 and located_detail.get_json()["meta"]["source_stamp"] == s1
    ld_exec = located_detail.get_json()["data"]["task"]["execution"]
    assert any(row["report_ref"] == created_report_ref for row in ld_exec["reports"])
    assert ld_exec["capabilities"]["create"] is True

    # 4) 历史正式计划（v1）使用 5 键 ARCHIVED_FIELD_SOURCE_KEYS，当前正式计划（v2）使用 12 键 EXECUTION_SOURCE_KEYS
    v2_plan_ref = new_ref()
    v2_task_ref = new_ref()
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point, receipt_ref) "
            "VALUES (2, ?, '2026-09-09T08:00:00', '2026-09-08T14:00:00', 1, 1, 'b3-a04-v2-adopt', '调度员', 'tester', "
            "'v2', 'candidate_adoption', ?, 'v2', ?, 'admission_official', '2026-09-08T14:00:00', 0, "
            '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-09T08:00:00', '2026-09-09T13:00:00', 0, ?)",
            (v2_plan_ref, new_ref(), new_ref(), uuid.uuid4().hex),
        )
        b1 = conn.execute(
            "SELECT r.ref AS batch_ref, b.batch_id, "
            + ", ".join("b." + c for c in VERSION_HEAD_FIELDS)
            + " FROM Batches b JOIN WorkbenchEntityRefs r ON r.kind='batch' AND r.active=1 AND r.entity_key=b.batch_id "
            "WHERE b.batch_id='FB1'"
        ).fetchone()
        head1 = {"batch_ref": b1["batch_ref"], "batch_id": b1["batch_id"]}
        for c in VERSION_HEAD_FIELDS:
            head1[c] = b1[c]
        ScheduleVersionArchiveRepository(conn).create(2, encode_version_batches([head1]), ())
        s1_row = conn.execute("SELECT * FROM Schedule WHERE version=1 AND op_id=61").fetchone()
        conn.execute(
            "INSERT INTO Schedule (version, task_ref, op_id, op_code, operation_ref, start_time, end_time, "
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "retention_reason, basis_kind, created_at) "
            "VALUES (2, ?, 61, 'FB1_01', ?, '2026-09-09T08:00:00', '2026-09-09T13:00:00', ?, ?, 0, 'FB1', 'urgent', 1, "
            "'车削', ?, '车削', 'internal', 0, 1800000000, 10, 6, 10, 'run_admission', "
            "'FM1', ?, '车床1', 'FO1', ?, '赵工', 'none', 'planned', ?)",
            (
                v2_task_ref,
                s1_row["operation_ref"],
                s1_row["start_us"],
                s1_row["end_us"],
                s1_row["op_type_ref"],
                s1_row["machine_ref"],
                s1_row["operator_ref"],
                STAMP,
            ),
        )
        conn.execute(
            "INSERT INTO ScheduleVersionRelations(version, predecessor_refs_json) VALUES (2, ?)",
            (json.dumps({s1_row["operation_ref"]: []}),),
        )
        conn.execute(
            "INSERT INTO ScheduleCriticalChain(version, critical_task_refs_json, critical_edges_json) VALUES (2, ?, '[]')",
            (json.dumps([v2_task_ref]),),
        )
        conn.commit()

    hist_list = client.post(f"{EXEC}/tasks", json={"plan_ref": plan_ref})
    hist_detail = client.post(f"{EXEC}/tasks/{task_ref}", json={"plan_ref": plan_ref})
    assert hist_list.status_code == 200 and hist_detail.status_code == 200
    hs = hist_list.get_json()["meta"]["source_stamp"]
    assert hist_detail.get_json()["meta"]["source_stamp"] == hs
    assert len(hs.split(",")) == 5

    cur_list = client.post(f"{EXEC}/tasks", json={"plan_ref": v2_plan_ref})
    cur_detail = client.post(f"{EXEC}/tasks/{v2_task_ref}", json={"plan_ref": v2_plan_ref})
    assert cur_list.status_code == 200 and cur_detail.status_code == 200
    cs = cur_list.get_json()["meta"]["source_stamp"]
    assert cur_detail.get_json()["meta"]["source_stamp"] == cs
    assert len(cs.split(",")) == 12


def test_b3_a04_no_plan_clamps_page_and_returns_12_key_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A04 + N01：无正式计划空库下超页夹取回第 1 页且按当前 12 键输出 meta.source_stamp。"""
    from tests._support import shared_app

    empty_db = clone_schema_db(tmp_path / "no_plan.db")
    for name, env_key in (("logs", "APS_LOG_DIR"), ("backups", "APS_BACKUP_DIR")):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(env_key, str(directory))
    monkeypatch.setenv("APS_ENV", "development")
    monkeypatch.setenv("APS_DB_PATH", str(empty_db))
    with shared_app.borrow_shared_client() as empty_client:
        no_plan = empty_client.post(f"{EXEC}/tasks", json={"page": 5, "size": 20})
        assert no_plan.status_code == 200, no_plan.get_json()
        np_body = no_plan.get_json()
        assert np_body["data"]["plan"] is None
        assert np_body["data"]["page"]["number"] == 1
        assert np_body["data"]["tasks"] == []
        assert len(np_body["meta"]["source_stamp"].split(",")) == 12


def test_b3_a05_report_and_catalog_page_clamping_and_export_strict_page(env: Tuple[Any, Path, str, str]) -> None:
    """A05：/analytics 与四类 /reports 目录超页夹取回显实页（空集返第 1 页）；同实页导出 200 而错页导出 400。"""
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    t0 = _task_detail(client, task_ref, plan_ref)
    assert (
        client.post(
            f"{EXEC}/tasks/{task_ref}/reports",
            json={
                "request_key": "b3-a05-seed-rep-0001",
                "input": {
                    "expected_summary": _expected_summary(t0),
                    "actual_start": "2026-09-09T08:00:00",
                    "actual_end": "2026-09-09T11:00:00",
                    "completed_quantity": 10,
                    "effective_processing_hours": 3.0,
                    "actual_machine_ref": m1,
                    "actual_operator_ref": o1,
                    "remark": "a05-report-seed",
                },
            },
        ).status_code
        == 200
    )

    # 1) /analytics 超页夹取回第 1 页并有实数据；实页导出 200，原越界页导出 400
    ana = client.get(f"{API}/analytics", query_string={"plan_ref": plan_ref, "page": 999, "size": 10})
    assert ana.status_code == 200, ana.get_json()
    ana_body = ana.get_json()
    assert ana_body["data"]["page"]["number"] == 1
    assert ana_body["data"]["page"]["pages"] == 1
    assert len(ana_body["data"]["rows"]) == 1
    ana_snap = {"as_of": ana_body["meta"]["as_of"], "source_stamp": ana_body["meta"]["source_stamp"]}
    ana_sort = ana_body["data"]["page"]["sort"][0]
    exp_bad = client.get(
        f"{API}/analytics/export",
        query_string={
            "plan_ref": plan_ref,
            "page": 999,
            "size": 10,
            "sort": ana_sort["field"],
            "direction": ana_sort["direction"],
            "format": "csv",
            **ana_snap,
        },
    )
    assert exp_bad.status_code == 400 and exp_bad.get_json()["error"]["code"] == "invalid_input"
    exp_ok = client.get(
        f"{API}/analytics/export",
        query_string={
            "plan_ref": plan_ref,
            "page": ana_body["data"]["page"]["number"],
            "size": 10,
            "sort": ana_sort["field"],
            "direction": ana_sort["direction"],
            "format": "csv",
            **ana_snap,
        },
    )
    assert exp_ok.status_code == 200 and len(exp_ok.data) > 10

    # 空集超页夹取回第 1 页且 0 行
    ana_empty = client.get(
        f"{API}/analytics",
        query_string={"plan_ref": plan_ref, "focus": "unreported", "page": 5, "size": 10},
    )
    assert ana_empty.status_code == 200, ana_empty.get_json()
    ae_data = ana_empty.get_json()["data"]
    assert ae_data["page"]["number"] == 1 and ae_data["page"]["pages"] == 1 and ae_data["rows"] == []

    # 2) 四类专题目录超页夹取回显实页，实页导出 200 而错页导出 400
    for kind in ("overdue", "downtime", "utilization", "official-review"):
        qs: Dict[str, Any] = {"plan_ref": plan_ref, "size": 10}
        if kind in ("downtime", "utilization"):
            qs.update(window_date_from="2026-09-09", window_date_to="2026-09-12")
        resp = client.get(f"{API}/reports/{kind}", query_string={**qs, "page": 999})
        assert resp.status_code == 200, (kind, resp.get_json())
        body = resp.get_json()
        page_meta = body["data"]["page"]
        assert page_meta["number"] == 1 and page_meta["pages"] == 1, (kind, page_meta)
        snap = {"as_of": body["meta"]["as_of"], "source_stamp": body["meta"]["source_stamp"]}
        sort0 = page_meta["sort"][0]
        fmt = "xlsx" if kind == "official-review" else "csv"
        bad = client.get(
            f"{API}/reports/{kind}/export",
            query_string={
                **qs,
                "page": 999,
                "sort": sort0["field"],
                "direction": sort0["direction"],
                "format": fmt,
                **snap,
            },
        )
        assert bad.status_code == 400 and bad.get_json()["error"]["code"] == "invalid_input", (kind, bad.get_json())
        good = client.get(
            f"{API}/reports/{kind}/export",
            query_string={
                **qs,
                "page": page_meta["number"],
                "sort": sort0["field"],
                "direction": sort0["direction"],
                "format": fmt,
                **snap,
            },
        )
        assert good.status_code == 200 and len(good.data) > 0, (kind, good.status_code)
