"""工时校准底盘与同步决策导出高杠杆套件：校准分页/筛选/分面/窄读导出一致性与大参考集分块契约。"""

from __future__ import annotations

import csv
import io
import json
from copy import deepcopy
from typing import Any, Dict, Optional, Tuple

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.history.export import write_history_export
from core.services.workbench.history.queries import read_history_all
from tests.workbench.wb_catalog_support import NOW
from tests.workbench.wb_ledger_support import completed
from tests.workbench.wb_ledger_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import lineage_case as lineage_case  # noqa: F401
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


def test_calibration_pagination_facets_and_status_filtering(lineage_case):
    case = lineage_case
    completed(case, [1, 2, 3, 4, 5], prefix="CAL-FILT", version=2)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
            "VALUES ('P1',2,'T1','Turning','internal',0,3600000000)"
        )
        settle_part_workflows(case.conn, ["P1"], now=NOW)
    empty_tpl_id = case.conn.execute("SELECT id FROM PartOperations WHERE part_no='P1' AND seq=2").fetchone()[0]
    suggested_ref = case.ref("template_operation", str(case.template_id))
    empty_ref = case.ref("template_operation", str(empty_tpl_id))

    app = _make_calibration_app(case.conn, clock=lambda: NOW)
    client = app.test_client()

    p1 = client.get("/api/workbench/v1/calibration", query_string={"page": 1, "size": 1})
    p2 = client.get("/api/workbench/v1/calibration", query_string={"page": 2, "size": 1})
    assert p1.status_code == 200 and p2.status_code == 200
    d1, d2 = p1.get_json()["data"], p2.get_json()["data"]
    assert d1["page"]["total"] == 2
    assert (d1["page"]["number"], d2["page"]["number"]) == (1, 2)
    assert len(d1["items"]) == 1 and len(d2["items"]) == 1
    refs1 = {item["template_operation_ref"] for item in d1["items"]}
    refs2 = {item["template_operation_ref"] for item in d2["items"]}
    assert refs1 | refs2 == {suggested_ref, empty_ref} and refs1.isdisjoint(refs2)

    facets = client.get("/api/workbench/v1/calibration/facets/status")
    assert facets.status_code == 200
    by_label = {item["label"]: (item["key"], item["count"]) for item in facets.get_json()["data"]["options"]}
    assert {label: count for label, (_key, count) in by_label.items()} == {"已有建议": 1, "数据不足": 1}

    for label, expected_status, expected_ref in (
        ("已有建议", "suggested", suggested_ref),
        ("数据不足", "insufficient_data", empty_ref),
    ):
        filtered = client.get(
            "/api/workbench/v1/calibration",
            query_string={
                "column_filters": json.dumps({"status": {"mode": "include", "values": [by_label[label][0]]}})
            },
        )
        assert filtered.status_code == 200
        fdata = filtered.get_json()["data"]
        assert fdata["page"]["total"] == 1
        assert [(item["status"], item["template_operation_ref"]) for item in fdata["items"]] == [
            (expected_status, expected_ref)
        ]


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
    snap_ref = {
        "as_of": list_resp.get_json()["meta"]["as_of"],
        "source_stamp": list_resp.get_json()["meta"]["source_stamp"],
    }
    detail_resp = client.get(f"/api/workbench/v1/calibration/{tpl_ref}", query_string={**snap_ref})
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

    csv_resp = client.get("/api/workbench/v1/calibration/export", query_string={"format": "csv", **snap_ref})
    assert csv_resp.status_code == 200
    assert csv_resp.headers["X-Workbench-As-Of"] == snap_ref["as_of"]
    assert {k for k in csv_resp.headers.keys() if k.startswith("X-Workbench-")} == {
        "X-Workbench-As-Of",
        "X-Workbench-Row-Count",
    }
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

    xlsx_resp = client.get("/api/workbench/v1/calibration/export", query_string={"format": "xlsx", **snap_ref})
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.headers["X-Workbench-As-Of"] == snap_ref["as_of"]
    assert {k for k in xlsx_resp.headers.keys() if k.startswith("X-Workbench-")} == {
        "X-Workbench-As-Of",
        "X-Workbench-Row-Count",
    }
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
        assert "来源限制" not in meta_map
    finally:
        wb.close()


# ---- 同步决策导出与大参考集契约 ----


@pytest.fixture(scope="module")
def materialized_history_export(tmp_path_factory):
    with four_source_case(tmp_path_factory.mktemp("suite-a-export-direct")) as case:
        refs = case.history_refs
        history = read_history_all(
            case.conn,
            {
                "timeline": "official",
                "selected_entry_ref": "plan:" + refs["trial_plan_ref"],
                "reference_run_ref": refs["run_ref"],
                "metric_keys": [
                    "expected_operation_count",
                    "overdue_count",
                    "makespan_hours",
                    "machine_utilization_ratio",
                ],
            },
        )
    snap = "2026-10-17T12:00:00"
    return history, snap


def test_history_export_handles_large_refs_in_csv_and_xlsx(materialized_history_export):
    source, snap = materialized_history_export

    # 大参考集在 CSV 与 XLSX 中分块保真且单格不超 32767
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
    with csv_file.stream as stream:
        csv_bytes = stream.read()
    assert csv_file.stream.closed
    csv_rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    headers, body_rows = csv_rows[0], csv_rows[1:]
    assert exported_history_references(headers, body_rows) == expected
    assert all(len(v) <= 32767 for r in body_rows for v in r)

    xlsx_file = write_history_export(large, snap, "xlsx", "entries")
    with xlsx_file.stream as stream:
        xlsx_bytes = stream.read()
    assert xlsx_file.stream.closed
    wb = load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    try:
        ws = wb["历史记录"]
        xlsx_headers = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        xlsx_body = [list(row) for row in ws.iter_rows(min_row=2, max_col=len(xlsx_headers), values_only=True)]
    finally:
        wb.close()
    assert exported_history_references(xlsx_headers, xlsx_body) == expected
    assert all(len(str(v)) <= 32767 for r in xlsx_body for v in r if v is not None)
