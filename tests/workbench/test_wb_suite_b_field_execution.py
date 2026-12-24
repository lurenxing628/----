"""Domain B 收口套件（现场报工、执行账本与报表域）：覆盖现场任务列表与详情、分次报工录入/补录/更正/
撤销预检与撤销冲销及完工数量守恒、冲突校验（时间重叠/超量/临时顶岗）、报工 XLSX 模板/导出/导入预检确认、
现场完工预计与暂停/取消暂停、以及生产分析与标准报表（overdue/downtime/utilization/official-review）口径。"""

from __future__ import annotations

import csv
import json
from contextlib import closing
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Dict, Tuple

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
            "INSERT INTO Machines(machine_id, name, category, status, remark, team_id, created_at, updated_at) VALUES "
            "('FM1', '车床1', 'precision', 'active', '', 'T1', ?, ?), "
            "('FM2', '车床2', 'precision', 'active', '', 'T1', ?, ?)",
            (STAMP, STAMP, STAMP, STAMP),
        )
        conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('FM1', 'FT1'), ('FM2', 'FT1')")
        conn.execute(
            "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, team_id, created_at, updated_at) VALUES "
            "('FO1', '赵工', 'active', 1, '', 'T1', ?, ?), "
            "('FO2', '钱工', 'active', 1, '', 'T1', ?, ?)",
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
            "INSERT INTO MachineDowntimes(id, machine_id, scope_type, scope_value, start_time, end_time, "
            "start_us, end_us, reason_code, reason_detail, status, created_at, updated_at) "
            "VALUES (71, 'FM1', 'machine', 'FM1', '2026-09-10 08:00:00', '2026-09-10 10:00:00', ?, ?, 'maintenance', '例检', 'active', ?, ?)",
            (datetime_to_us(datetime(2026, 9, 10, 8)), datetime_to_us(datetime(2026, 9, 10, 10)), STAMP, STAMP),
        )
        plan_ref = new_ref()
        task_ref = new_ref()
        conn.execute(
            "INSERT INTO ScheduleHistory (version, plan_ref, schedule_time, adopted_at, batch_count, op_count, "
            "request_key, declared_operator, application_operator, reason, source_kind, source_ref, source_label, "
            "run_ref, baseline_kind, baseline_captured_at, baseline_captured_task_count, material_policy_json, "
            "plan_start_time, plan_end_time, end_includes_point) "
            "VALUES (1, ?, '2026-09-09T08:00:00', '2026-09-08T12:00:00', 1, 1, 'seed-field-v1', '调度员', 'tester', "
            "'seed', 'candidate_adoption', ?, 'seed', ?, 'admission_official', '2026-09-08T12:00:00', 0, "
            '\'{"start_date":"2026-09-09","end_date":"2026-09-30","ready_check":true,"material_strategy":"strict"}\', '
            "'2026-09-09T08:00:00', '2026-09-09T13:00:00', 0)",
            (plan_ref, new_ref(), new_ref()),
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


def test_field_report_create_supplement_correct_void_and_quantity_conservation(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")

    # 1) 创建第一条进行中报工（未填结束时间与数量），再补录完工 4 件
    t0 = _task_detail(client, task_ref, plan_ref)
    create_resp = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-rep-create-01",
            "write_token": t0["execution"]["write_context"]["write_token"],
            "input": {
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
    rep1 = t1["execution"]["reports"][0]
    report_ref = rep1["report_ref"]
    supp = client.post(
        f"{EXEC}/reports/{report_ref}/supplement",
        json={
            "request_key": "wb-suite-b-rep-supp-0001",
            "write_token": rep1["write_context"]["write_token"],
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
            "write_token": rep2["write_context"]["write_token"],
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
            "write_token": t3["execution"]["write_context"]["write_token"],
            "input": {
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
            "write_token": vp_data["write_context"]["write_token"],
            "input": void_payload,
        },
    )
    assert vd.status_code == 200, vd.get_json()
    t5 = _task_detail(client, task_ref, plan_ref)
    assert t5["execution"]["known_completed_quantity"] == 6 and t5["execution"]["execution_state"] == "partial"


def test_field_progress_estimate_pause_and_report_files_roundtrip(env: Tuple[Any, Path, str, str]) -> None:
    client, db_path, plan_ref, task_ref = env
    m1 = _ref(db_path, "machine", "FM1")
    o1 = _ref(db_path, "operator", "FO1")
    t0 = _task_detail(client, task_ref, plan_ref)
    op_ref = t0["operation_ref"]

    # 先提交一条在制报工，再登记完工预计、暂停与取消暂停
    rep = client.post(
        f"{EXEC}/tasks/{task_ref}/reports",
        json={
            "request_key": "wb-suite-b-prog-rep-001",
            "write_token": t0["execution"]["write_context"]["write_token"],
            "input": {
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

    est = client.post(
        f"{EXEC}/operations/{op_ref}/finish-estimate",
        json={
            "request_key": "wb-suite-b-prog-est-001",
            "input": {"estimated_finish_at": "2027-01-10T16:00:00", "declared_operator": "班组长"},
        },
    )
    assert est.status_code == 200, est.get_json()

    paused = client.post(
        f"{EXEC}/operations/{op_ref}/pause",
        json={
            "request_key": "wb-suite-b-prog-pause-01",
            "input": {"reason": "换刀待料", "declared_operator": "班组长"},
        },
    )
    assert paused.status_code == 200, paused.get_json()
    pause_ref = paused.get_json()["data"]["pause_ref"]
    cancel_p = client.post(
        f"{EXEC}/operations/{op_ref}/pause/cancel",
        json={"request_key": "wb-suite-b-prog-unp-001", "input": {"pause_ref": pause_ref}},
    )
    assert cancel_p.status_code == 200, cancel_p.get_json()

    # 报工模板下载、导出下载与 XLSX 预检往返（清空 report_no 作为新分次报工行，用 FM2/FO2 避免与 FM1/FO1 冲突）
    listed = client.post(f"{EXEC}/tasks", json={}).get_json()
    snap = listed["meta"]["snapshot_ref"]
    tpl = client.post(f"{EXEC}/files/template", json={"snapshot_ref": snap})
    assert tpl.status_code == 200 and int(tpl.headers["X-Workbench-Row-Count"]) >= 1
    exp = client.post(f"{EXEC}/files/export", json={"snapshot_ref": snap})
    assert exp.status_code == 200 and int(exp.headers["X-Workbench-Row-Count"]) >= 1
    exp_wb = openpyxl.load_workbook(BytesIO(exp.data), read_only=True, data_only=True)
    try:
        summary_rows = [list(r) for r in exp_wb["工序汇总"].iter_rows(values_only=True)]
    finally:
        exp_wb.close()
    assert summary_rows[0] == [
        "批次号",
        "分件编号",
        "工序",
        "计划应做",
        "累计完成",
        "剩余数量",
        "工序状态",
        "资料完整性",
    ]
    assert summary_rows[1][:3] == ["FB1", None, "1 车削"]

    rows = decode_reports(tpl.data, parsed_times={})
    assert len(rows) >= 1
    row0 = {"planned_machine_label": None, "planned_operator_label": None, **rows[0]["values"]}
    row0.update(
        report_no=None,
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
            "write_token": fp["write_context"]["write_token"],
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
                "write_token": t0["execution"]["write_context"]["write_token"],
                "input": {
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
    ana_snap = ana.get_json()["meta"]["snapshot_ref"]
    ana_exp = client.get(
        f"{API}/analytics/export",
        query_string={"plan_ref": plan_ref, "format": "csv", "snapshot_ref": ana_snap},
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
        assert resp.get_json()["ok"] is True
        snap = resp.get_json()["meta"]["snapshot_ref"]
        fmt = "xlsx" if kind == "official-review" else "csv"
        exp = client.get(
            f"{API}/reports/{kind}/export",
            query_string={**qs, "format": fmt, "snapshot_ref": snap},
        )
        assert exp.status_code == 200 and len(exp.data) > 0, (kind, exp.status_code)


def test_piece_summary_and_same_named_resources_in_reports_and_exports(env: Tuple[Any, Path, str, str]) -> None:
    """同名设备在分析/复盘/目录报表中以「编码 · 名称」区分、同类别顿号分隔，且现场报工《工序汇总》带分件编号。"""
    client, db_path, plan_ref, task_ref = env
    with closing(open_test_connection(str(db_path))) as conn:
        conn.execute("BEGIN")
        # 让两台设备同名“车床”，给 FO1 增加 FM2 授权，再补一个带分件编号 P-01 的批次加入第 1 版正式计划。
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
            "INSERT INTO BatchOperations(id, op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, "
            "machine_id, operator_id, setup_us, unit_us, created_at) "
            "VALUES (62, 'FB2_P01_01', 'FB2', 'P-01', 1, 'FT1', '车削', 'internal', 'FM2', 'FO2', 0, 1800000000, ?)",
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
            "start_us, end_us, is_point_event, batch_id, batch_priority, seq, piece_id, op_type_name, op_type_ref, "
            "op_type_label, source, setup_us, unit_us, quantity, remaining_quantity, batch_quantity, "
            "quantity_basis, machine_id, machine_ref, machine_label, operator_id, operator_ref, operator_label, "
            "retention_reason, basis_kind, created_at) "
            "VALUES (1, ?, 62, 'FB2_P01_01', ?, '2026-09-09T13:00:00', '2026-09-09T16:00:00', ?, ?, 0, 'FB2', 'normal', "
            "1, 'P-01', '车削', ?, '车削', 'internal', 0, 1800000000, 1, 1, 1, 'run_admission', "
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
            "write_token": t0["execution"]["write_context"]["write_token"],
            "input": {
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
            "write_token": t1["execution"]["write_context"]["write_token"],
            "input": {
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

    # 1) 报工导出《工序汇总》带分件编号，能区分共同工序与 P-01 单件
    listed = client.post(f"{EXEC}/tasks", json={}).get_json()
    exp_file = client.post(f"{EXEC}/files/export", json={"snapshot_ref": listed["meta"]["snapshot_ref"]})
    assert exp_file.status_code == 200
    exp_wb = openpyxl.load_workbook(BytesIO(exp_file.data), read_only=True, data_only=True)
    try:
        summary_rows = [list(r) for r in exp_wb["工序汇总"].iter_rows(values_only=True)]
    finally:
        exp_wb.close()
    assert summary_rows[0] == [
        "批次号",
        "分件编号",
        "工序",
        "计划应做",
        "累计完成",
        "剩余数量",
        "工序状态",
        "资料完整性",
    ]
    by_piece = {(r[0], r[1], r[2]): r for r in summary_rows[1:]}
    assert ("FB1", None, "1 车削") in by_piece and ("FB2", "P-01", "1 车削") in by_piece

    # 2) 现场分析与正式执行复盘 XLSX：编码 · 名称 + 同类别顿号分隔 + 机/人斜杠分隔
    ana = client.get(f"{API}/analytics", query_string={"plan_ref": plan_ref}).get_json()["data"]
    op1 = next(row for row in ana["rows"] if row["operation_label"] == "FB1_01 / 车削")
    assert op1["machine_label"] == "FM1 · 车床"
    assert op1["actual_machine_label"] == "FM1 · 车床、FM2 · 车床"
    assert op1["actual_operator_label"] == "FO1 · 赵工"

    off = client.get(f"{API}/reports/official-review", query_string={"plan_ref": plan_ref})
    off_xlsx = client.get(
        f"{API}/reports/official-review/export",
        query_string={"plan_ref": plan_ref, "format": "xlsx", "snapshot_ref": off.get_json()["meta"]["snapshot_ref"]},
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

    # 3) 资源负荷目录 CSV & XLSX：CSV 对齐编码 · 名称且无内部版本名/句号分号，XLSX 用“班表占用率(%)”且去内部版本列
    qs = {"plan_ref": plan_ref, "window_date_from": "2026-09-09", "window_date_to": "2026-09-12"}
    util_snap = client.get(f"{API}/reports/utilization", query_string=qs).get_json()["meta"]["snapshot_ref"]
    util_csv = client.get(
        f"{API}/reports/utilization/export", query_string={**qs, "format": "csv", "snapshot_ref": util_snap}
    )
    assert util_csv.status_code == 200
    util_text = util_csv.data.decode("utf-8-sig")
    assert "available_occupancy_v2" not in util_text and "。；" not in util_text
    util_rows = list(csv.DictReader(StringIO(util_text)))
    assert {"FM1 · 车床", "FM2 · 车床"} <= {r["资源"] for r in util_rows}

    util_xlsx = client.get(
        f"{API}/reports/utilization/export", query_string={**qs, "format": "xlsx", "snapshot_ref": util_snap}
    )
    assert util_xlsx.status_code == 200
    uwb = openpyxl.load_workbook(BytesIO(util_xlsx.data), read_only=True, data_only=True)
    try:
        m_headers = list(next(uwb["设备负荷"].iter_rows(values_only=True)))
        all_cells = [str(v) for s in uwb.worksheets for r in s.iter_rows(values_only=True) for v in r if v is not None]
    finally:
        uwb.close()
    assert "班表占用率(%)" in m_headers and "整窗占用率(%)" not in m_headers and "计算方式版本" not in m_headers
    assert all("available_occupancy_v2" not in text and "。；" not in text for text in all_cells)
