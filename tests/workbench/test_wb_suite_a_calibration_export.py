"""工时校准底盘与多进程决策导出高杠杆套件：校准分页/筛选/分面/窄读导出一致性、XLSX 子进程导出与大参考集分块契约。"""

from __future__ import annotations

import csv
import io
import json
import os
from concurrent.futures.process import BrokenProcessPool
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_action_values import FileDownload
from core.services.workbench.decision_file_export import write_decision_xlsx
from core.services.workbench.history.export import write_history_export
from core.services.workbench.history.queries import read_history_all
from core.services.workbench.run.decision_export import read_decision_export, write_run_decision_export
from tests.workbench.wb_catalog_support import NOW, current_database
from tests.workbench.wb_ledger_support import completed
from tests.workbench.wb_ledger_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import lineage_case as lineage_case  # noqa: F401
from tests.workbench.wb_run_support import FIRST_READ
from tests.workbench.wb_trial_support import exported_history_references, four_source_case
from web.routes.workbench.calibration import register_calibration_routes
from web.runtime_host import install_wall_clock


def _make_calibration_app(conn, *, clock):
    app = Flask("wb-suite-a-calibration")
    app.config.update(TESTING=True, SECRET_KEY="wb-suite-a-calibration")
    install_wall_clock(app, clock)
    bp = Blueprint("wb_suite_a_calibration", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _open_db():
        g.db = conn

    return app


def _seed_calibration_db(db_path):
    """构造 30 个模板（5 个已有建议 + 15 个数据收集中 + 10 个无样本）用于真库列表/分面/筛选验证。"""
    conn = current_database(db_path)
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T1', '车削')")
        conn.executemany(
            "INSERT INTO Parts(part_no, part_name) VALUES (?, ?)",
            [(f"P{i:03d}", f"零件{i:03d}") for i in range(3)],
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES (?, ?, 'T1', '车削', 'internal', 0, 3600000000)",
            [(f"P{p:03d}", seq) for p in range(3) for seq in range(1, 11)],
        )
        tpl_rows = conn.execute(
            """SELECT o.id, o.part_no, o.seq, r.ref, r.revision
               FROM PartOperations o
               JOIN WorkbenchEntityRefs r ON r.kind='template_operation' AND r.active=1
                    AND r.entity_key=CAST(o.id AS TEXT)
               ORDER BY o.id"""
        ).fetchall()
        assert len(tpl_rows) == 30

        batch_rows, op_rows, lineage_meta = [], [], []
        idx = 0
        for tpl_index, tpl in enumerate(tpl_rows):
            count = 10 if tpl_index < 5 else (2 if tpl_index < 20 else 0)
            for s in range(count):
                idx += 1
                batch_id = f"CB{idx:05d}"
                batch_rows.append((batch_id, tpl["part_no"], 10))
                op_rows.append((f"OP{idx:05d}", batch_id, tpl["seq"], "T1", "车削", "internal", 0, 3600000000))
                lineage_meta.append((tpl["ref"], tpl["revision"], idx, s))
        conn.executemany("INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, ?, ?)", batch_rows)
        conn.executemany(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            op_rows,
        )
        inst_rows = conn.execute(
            """SELECT bo.id, r.ref
               FROM BatchOperations bo
               JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(bo.id AS TEXT)
               ORDER BY bo.id"""
        ).fetchall()
        lineage_inserts, state_inserts = [], []
        for inst, (tpl_ref, tpl_rev, sample_idx, sub_idx) in zip(inst_rows, lineage_meta):
            finish = (datetime(2026, 9, 9, 7, 0, 0) + timedelta(hours=10 + sub_idx)).isoformat(timespec="seconds")
            lineage_inserts.append((f"{sample_idx:048x}", inst["ref"], tpl_ref, tpl_rev, 1, 0))
            state_inserts.append((inst["ref"], 1, 10, 0, 1, 0, 1, "2026-09-09T07:00:00", finish, str(10 + sub_idx), 0))
        conn.executemany(
            "INSERT INTO WorkbenchTemplateLineageOrigins("
            "lineage_ref, operation_ref, template_operation_ref, template_revision, source_eligible, instance_modified"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            lineage_inserts,
        )
        conn.executemany(
            "INSERT INTO OperationExecutionStates("
            "operation_ref, active_report_count, known_completed_quantity, unknown_quantity_count, "
            "internal_complete_flag, external_complete_flag, any_actual_end, first_actual_start, "
            "max_actual_end, known_effective_hours_text, unknown_hour_count"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            state_inserts,
        )
    return conn


def test_calibration_pagination_facets_and_status_filtering(tmp_path):
    conn = _seed_calibration_db(tmp_path / "calib.sqlite")
    try:
        app = _make_calibration_app(conn, clock=lambda: NOW)
        client = app.test_client()

        p1 = client.get("/api/workbench/v1/calibration", query_string={"page": 1, "size": 10})
        p2 = client.get("/api/workbench/v1/calibration", query_string={"page": 2, "size": 10})
        assert p1.status_code == 200 and p2.status_code == 200
        d1, d2 = p1.get_json()["data"], p2.get_json()["data"]
        assert d1["page"]["total"] == 30
        refs1 = {item["template_operation_ref"] for item in d1["items"]}
        refs2 = {item["template_operation_ref"] for item in d2["items"]}
        assert len(refs1) == 10 and len(refs2) == 10 and refs1.isdisjoint(refs2)

        facets = client.get("/api/workbench/v1/calibration/facets/status")
        assert facets.status_code == 200
        options = facets.get_json()["data"]["options"]
        counts = sorted(item["count"] for item in options)
        assert counts == [5, 25]

        suggested_key = next(item["key"] for item in options if item["count"] == 5)
        filtered = client.get(
            "/api/workbench/v1/calibration",
            query_string={"column_filters": json.dumps({"status": {"mode": "include", "values": [suggested_key]}})},
        )
        assert filtered.status_code == 200
        assert filtered.get_json()["data"]["page"]["total"] == 5
        assert len(filtered.get_json()["data"]["items"]) == 5
    finally:
        conn.close()


def test_calibration_detail_and_export_align_sample_revisions(lineage_case):
    case = lineage_case
    tpl_ref = case.ref("template_operation", str(case.template_id))
    op_ids, reports = completed(case, [1, 2, 3, 4, 5], prefix="CAL-EXP", version=2)
    original = case.report_projection(reports[0]["report_ref"])
    corrected = case.command(
        "correct",
        original.report_ref,
        {
            "completed_quantity": 6,
            "effective_processing_hours": 6.0,
            "actual_end": "2026-09-09T06:00:00",
            "remark": "revision alignment",
            "original_revision_ref": original.revision_ref,
            "reason": "校准样本更正",
            "declared_operator": "质检员",
        },
    )["data"]["rows"][0]
    case.command(
        "create",
        case.task(2, op_ids[0]),
        case.values(
            4, effective_processing_hours=4.0, actual_start="2026-09-09T06:00:00", actual_end="2026-09-09T10:05:00"
        ),
    )
    assert corrected["revision_ref"] != original.revision_ref

    app = _make_calibration_app(case.conn, clock=lambda: NOW)
    client = app.test_client()
    list_resp = client.get("/api/workbench/v1/calibration")
    assert list_resp.status_code == 200, list_resp.get_json()
    snap_ref = list_resp.get_json()["meta"]["snapshot_ref"]
    detail_resp = client.get(f"/api/workbench/v1/calibration/{tpl_ref}", query_string={"snapshot_ref": snap_ref})
    assert detail_resp.status_code == 200, detail_resp.get_json()
    detail = detail_resp.get_json()["data"]["suggestion"]
    assert detail["status"] == "suggested"
    assert len(detail["sample_revisions"]) == 5
    assert [len(item["report_revision_refs"]) for item in detail["sample_revisions"]] == [2, 1, 1, 1, 1]

    expected_headers = [
        "图号",
        "零件名称",
        "工序号",
        "工序名称",
        "工序来源",
        "原定额（小时/件）",
        "建议定额（小时/件）",
        "偏差百分比",
        "偏差计算状态",
        "可用完工记录数",
        "待核对完工记录数",
        "剔除原因",
        "数据截至",
        "筛选范围",
    ]
    expected_as_of = NOW.isoformat(timespec="seconds").replace("T", " ")

    csv_resp = client.get(
        "/api/workbench/v1/calibration/export", query_string={"format": "csv", "snapshot_ref": snap_ref}
    )
    assert csv_resp.status_code == 200
    csv_reader = csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig")))
    assert csv_reader.fieldnames == expected_headers
    csv_rows = list(csv_reader)
    assert len(csv_rows) == 1
    row0 = csv_rows[0]
    assert row0["图号"] == detail["part_no"]
    assert row0["零件名称"] == detail["part_name"]
    assert int(row0["工序号"]) == detail["sequence"]
    assert row0["工序名称"] == detail["operation_label"]
    assert row0["工序来源"] == "自制"
    assert float(row0["原定额（小时/件）"]) == pytest.approx(detail["old_unit_hours"])
    assert float(row0["建议定额（小时/件）"]) == pytest.approx(detail["suggested_unit_hours"])
    assert float(row0["偏差百分比"]) == pytest.approx(detail["deviation_percent"])
    assert row0["偏差计算状态"] == "按原定额计算相对偏差"
    assert int(row0["可用完工记录数"]) == detail["sample_count"] == 5
    assert int(row0["待核对完工记录数"]) == detail["candidate_count"]
    expected_exclusions = (
        "；".join(f"{item['message']}（{item['count']} 条记录）" for item in detail["exclusion_reasons"])
        if detail["exclusion_reasons"]
        else "无"
    )
    assert row0["剔除原因"] == expected_exclusions
    assert row0["数据截至"] == expected_as_of
    assert "排序：图号 · 顺序：升序" in row0["筛选范围"]

    xlsx_resp = client.get(
        "/api/workbench/v1/calibration/export", query_string={"format": "xlsx", "snapshot_ref": snap_ref}
    )
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True, data_only=True)
    try:
        assert wb.sheetnames == ["校准建议", "范围与计算方式"]
        sheet_rows = list(wb["校准建议"].iter_rows(values_only=True))
        assert list(sheet_rows[0]) == expected_headers
        assert len(sheet_rows) == 2
        xrow = dict(zip(expected_headers, sheet_rows[1]))
        assert xrow["图号"] == detail["part_no"]
        assert xrow["零件名称"] == detail["part_name"]
        assert xrow["工序号"] == detail["sequence"]
        assert xrow["工序名称"] == detail["operation_label"]
        assert xrow["工序来源"] == "自制"
        assert xrow["原定额（小时/件）"] == pytest.approx(detail["old_unit_hours"])
        assert xrow["建议定额（小时/件）"] == pytest.approx(detail["suggested_unit_hours"])
        assert xrow["偏差百分比"] == pytest.approx(detail["deviation_percent"])
        assert xrow["偏差计算状态"] == "按原定额计算相对偏差"
        assert xrow["可用完工记录数"] == detail["sample_count"] == 5
        assert xrow["待核对完工记录数"] == detail["candidate_count"]
        assert xrow["剔除原因"] == expected_exclusions
        assert xrow["数据截至"] == expected_as_of
        assert xrow["筛选范围"] == row0["筛选范围"] and "排序：图号 · 顺序：升序" in xrow["筛选范围"]
        meta_map = dict(wb["范围与计算方式"].iter_rows(values_only=True))
        assert meta_map["数据来源"] == "生产库"
        assert meta_map["数据截至"] == expected_as_of
        assert meta_map["筛选范围"] == row0["筛选范围"] and "排序：图号 · 顺序：升序" in meta_map["筛选范围"]
    finally:
        wb.close()


# ---- 决策子进程导出与大参考集契约 ----


@pytest.fixture(scope="module")
def materialized_exports(tmp_path_factory):
    with four_source_case(tmp_path_factory.mktemp("suite-a-export-process")) as case:
        refs = case.history_refs
        run, _ = read_decision_export(
            case.conn, refs["run_ref"], "overview", **FIRST_READ, selected_candidate_ref=refs["candidate_ref"]
        )
        history, _ = read_history_all(
            case.conn,
            {
                "timeline": "official",
                "selected_entry_ref": "adoption:" + refs["trial_receipt_ref"],
                "reference_run_ref": refs["run_ref"],
                "metric_keys": [
                    "expected_operation_count",
                    "overdue_count",
                    "makespan_hours",
                    "machine_utilization_ratio",
                ],
            },
            bind_snapshot=lambda scope, state: scope,
        )
    snap = {"snapshot_ref": "s" * 32, "as_of": "2026-10-17T12:00:00"}
    return {"run": (run, snap, "overview"), "history": (history, snap, "all")}


def _workbook_values_and_types(content):
    wb = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    try:
        return [
            (
                sheet.title,
                [tuple((cell.value, type(cell.value), cell.data_type) for cell in row) for row in sheet.iter_rows()],
            )
            for sheet in wb.worksheets
        ]
    finally:
        wb.close()


@pytest.mark.parametrize("kind", ["run", "history"])
def test_spawned_xlsx_matches_direct_writer(materialized_exports, kind):
    source, snap, section = materialized_exports[kind]
    writer = write_run_decision_export if kind == "run" else write_history_export
    direct = writer(source, snap, "xlsx", section)
    spawned = write_decision_xlsx(writer, source, snap, section)
    assert isinstance(spawned, FileDownload)
    assert (spawned.filename, spawned.mime_type, spawned.row_count) == (
        direct.filename,
        direct.mime_type,
        direct.row_count,
    )
    actual = _workbook_values_and_types(spawned.content)
    assert actual and actual == _workbook_values_and_types(direct.content)


def test_spawned_xlsx_handles_large_refs_in_csv_and_xlsx_and_worker_crash(materialized_exports):
    source, snap, _section = materialized_exports["history"]

    # 1. 大参考集在 CSV 与 XLSX 中分块保真且单格不超 32767
    large = deepcopy(source)
    entry = next(item for item in large["entries"] if item["scope"]["operation_refs"] is not None)
    large["entries"] = [entry]
    keys = large["filters"]["metric_keys"] = ["overdue_count", "makespan_hours", "machine_utilization_ratio"]
    operations = [f"{index:048x}" for index in range(1, 901)]
    batch_ref = entry["scope"]["batch_refs"][0]
    entry["scope"].update(operation_refs=operations, operation_count=len(operations))
    entry["scope"]["batch_quantity"]["covered_batch_refs"] = [batch_ref]
    resources = [f"{index:048x}" for index in (900002, 900001)]
    entry["reading_context"]["resource_window"]["cohort"].update(machine_refs=resources, operator_refs=[])
    for key in keys:
        entry["metrics"][key].update(covered_batch_refs=None, covered_operation_refs=None, covered_resource_refs=None)
    entry["metrics"]["overdue_count"].update(covered_batch_refs=[batch_ref], closed_out_batch_refs=[])
    entry["metrics"]["makespan_hours"]["covered_operation_refs"] = operations
    entry["metrics"]["machine_utilization_ratio"]["covered_resource_refs"] = resources
    expected: Dict[Tuple[Any, Optional[str], str], Any] = {
        (entry["entry_ref"], None, path): val
        for path, val in (
            ("scope.batch_quantity.covered_batch_refs", [batch_ref]),
            ("scope.batch_refs", entry["scope"]["batch_refs"]),
            ("scope.operation_refs", operations),
            ("reading_context.resource_window.cohort.machine_refs", resources),
            ("reading_context.resource_window.cohort.operator_refs", []),
        )
    }
    expected.update(
        {
            (entry["entry_ref"], key, field): entry["metrics"][key][field]
            for key in keys
            for field in (
                "covered_batch_refs",
                "covered_operation_refs",
                "covered_resource_refs",
                "closed_out_batch_refs",
            )
        }
    )
    csv_file = write_history_export(large, snap, "csv", "entries")
    csv_rows = list(csv.reader(io.StringIO(csv_file.content.decode("utf-8-sig"))))
    headers, body_rows = csv_rows[0], csv_rows[1:]
    assert exported_history_references(headers, body_rows) == expected
    assert all(len(v) <= 32767 for r in body_rows for v in r)

    xlsx_file = write_decision_xlsx(write_history_export, large, snap, "entries")
    wb = load_workbook(io.BytesIO(xlsx_file.content), read_only=True, data_only=True)
    try:
        ws = wb["历史记录"]
        xlsx_headers = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        xlsx_body = [list(row) for row in ws.iter_rows(min_row=2, max_col=len(xlsx_headers), values_only=True)]
    finally:
        wb.close()
    assert exported_history_references(xlsx_headers, xlsx_body) == expected
    assert all(len(str(v)) <= 32767 for r in xlsx_body for v in r if v is not None)

    # 2. 子进程异常退出映射为 BrokenProcessPool
    class _ExitOnUnpickle:
        def __reduce__(self):
            return os._exit, (7,)

    with pytest.raises(BrokenProcessPool):
        write_decision_xlsx(write_history_export, {"crash": _ExitOnUnpickle()}, snap, "all")
