"""Empirical verification of compact CalibrationEvaluatedChassis, narrow export reads, and single-pass as_of isolation."""

import csv
import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event

from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration import EXPORT_TOO_LARGE_MESSAGE
from core.services.workbench.calibration import facts as calibration_facts
from core.services.workbench.calibration import method as calibration_method
from core.services.workbench.calibration import table as calibration_table_logic
from core.services.workbench.calibration.method import CalibrationSuggestion
from core.services.workbench.calibration.service import WorkbenchCalibrationService
from core.shared.strict_json import canonical_json
from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
from tests.workbench.execution_ledger_support import NOW, current_database
from tests.workbench.template_lineage_support import completed
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401
from web.read_cache import get_read_cache
from web.routes.workbench import calibration_table as calibration_table_routes
from web.routes.workbench.calibration import register_calibration_routes
from web.runtime_host import install_wall_clock


def _make_app(conn_factory, *, clock):
    app = Flask("calibration-chassis-test")
    app.config.update(TESTING=True, SECRET_KEY="calibration-chassis-test")
    install_wall_clock(app, clock)
    bp = Blueprint("calibration_chassis_test", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _open_db():
        g.db, g._close_db = conn_factory()

    @app.teardown_request
    def _close_db(_exc):
        if getattr(g, "_close_db", False) and getattr(g, "db", None) is not None:
            g.db.close()

    return app


def _seed_10k_templates_20k_samples(db_path):
    """Build a real SQLite database with 10,000 active templates and 20,000 completed samples."""
    conn = current_database(db_path)
    num_parts = 500
    ops_per_part = 20  # 500 * 20 = 10,000 active templates
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T1', '车削')")
        conn.executemany(
            "INSERT INTO Parts(part_no, part_name) VALUES (?, ?)",
            [(f"P{i:04d}", f"零件{i:04d}") for i in range(num_parts)],
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES (?, ?, 'T1', '车削', 'internal', 0, 3600000000)",
            [(f"P{p:04d}", seq) for p in range(num_parts) for seq in range(1, ops_per_part + 1)],
        )

        # Fetch all 10,000 template refs in insertion order.
        tpl_rows = conn.execute(
            """SELECT o.id, o.part_no, o.seq, r.ref, r.revision
               FROM PartOperations o
               JOIN WorkbenchEntityRefs r ON r.kind='template_operation' AND r.active=1
                    AND r.entity_key=CAST(o.id AS TEXT)
               ORDER BY o.id"""
        ).fetchall()
        assert len(tpl_rows) == 10000

        # Create 20,000 batches/operations:
        # - First 100 templates get 10 completed samples each (1,000 samples -> 100 "suggested" templates)
        # - Next 9,500 templates get 2 completed samples each (19,000 samples -> 9,500 "collecting" templates)
        # - Remaining 400 templates get 0 samples -> "insufficient_data"
        # Total = 20,000 completed instances!
        batch_rows = []
        op_rows = []
        lineage_meta = []  # (template_ref, template_revision, sample_idx)
        idx = 0
        for tpl_index, tpl in enumerate(tpl_rows):
            count = 10 if tpl_index < 100 else (2 if tpl_index < 9600 else 0)
            for s in range(count):
                idx += 1
                batch_id = f"B{idx:06d}"
                batch_rows.append((batch_id, tpl["part_no"], 10))
                op_rows.append((f"OP{idx:06d}", batch_id, tpl["seq"], "T1", "车削", "internal", 0, 3600000000))
                lineage_meta.append((tpl["ref"], tpl["revision"], idx, s))
        assert len(op_rows) == 20000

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
        assert len(inst_rows) == 20000

        lineage_inserts = []
        state_inserts = []
        for inst, (tpl_ref, tpl_rev, sample_idx, sub_idx) in zip(inst_rows, lineage_meta):
            op_ref = inst["ref"]
            lineage_ref = f"{sample_idx:048x}"
            lineage_inserts.append((lineage_ref, op_ref, tpl_ref, tpl_rev, 1, 0))
            finish = (datetime(2026, 9, 9, 7, 0, 0) + timedelta(hours=10 + sub_idx)).isoformat(timespec="seconds")
            hours_text = str(10 + sub_idx)
            state_inserts.append((op_ref, 1, 10, 0, 1, 0, 1, "2026-09-09T07:00:00", finish, hours_text, 0))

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


def test_calibration_10k_templates_20k_samples_chassis_compact_and_paginates_once(tmp_path, monkeypatch):
    """10,000 模板 × 20,000 样本上限下底盘不含 samples_by_ref/cells_by_ref 且驻留全局 K=2 快照槽，
    连续翻页/列筛选/筛选框只评估 1 次，且普通列表零构造 TableCell。"""
    db_path = tmp_path / "calib-10k-20k.sqlite"
    conn = _seed_10k_templates_20k_samples(db_path)
    try:
        eval_calls = []
        orig_eval = calibration_table_routes.evaluate_calibration

        def tracked_eval(rows, *, as_of):
            eval_calls.append(as_of)
            return orig_eval(rows, as_of=as_of)

        cell_columns = []
        orig_column_cell = calibration_table_logic.column_cell

        def tracked_column_cell(row, column):
            cell_columns.append(column)
            return orig_column_cell(row, column)

        monkeypatch.setattr(calibration_table_routes, "evaluate_calibration", tracked_eval)
        monkeypatch.setattr(calibration_table_logic, "column_cell", tracked_column_cell)

        app = _make_app(lambda: (conn, False), clock=lambda: NOW)
        client = app.test_client()

        # 1. 第 1 页（无列筛选）：冷构建 1 次底盘，零 TableCell 构造。
        page1 = client.get("/api/workbench/v1/calibration", query_string={"page": 1, "size": 20})
        assert page1.status_code == 200, page1.get_json()
        body1 = page1.get_json()
        token = body1["meta"]["snapshot_ref"]
        assert body1["data"]["page"] == {"number": 1, "size": 20, "total": 10000, "pages": 500}
        assert body1["data"]["summary"]["total"] == 10000
        assert body1["data"]["summary"]["suggested"] == 100
        assert body1["data"]["summary"]["collecting"] == 9500
        assert len(eval_calls) == 1
        assert cell_columns == []

        # 核验底盘结构与常驻快照槽：无 samples_by_ref、无 cells_by_ref、驻留在全局 K=2 快照槽中。
        cache = get_read_cache(app)
        cached_entries = list(cache._snapshots.values())
        assert len(cached_entries) == 1
        assert len(cache._entries) == 0
        chassis = cached_entries[0].payload
        assert not hasattr(chassis, "cells_by_ref")
        assert not hasattr(chassis, "facts")
        assert not hasattr(chassis.evaluation, "samples_by_ref")
        assert len(chassis.evaluation.rows) == 10000
        assert isinstance(chassis.evaluation.rows[0], CalibrationSuggestion)

        # 2. 连续翻第 2、3 页：命中共用基础键，0 次重建底盘、0 次 TableCell 构造，且三页各含 20 条独立建议共 60 条。
        page2 = client.get("/api/workbench/v1/calibration", query_string={"page": 2, "size": 20, "snapshot_ref": token})
        page3 = client.get("/api/workbench/v1/calibration", query_string={"page": 3, "size": 20, "snapshot_ref": token})
        assert page2.status_code == 200 and page3.status_code == 200
        items1 = body1["data"]["items"]
        items2 = page2.get_json()["data"]["items"]
        items3 = page3.get_json()["data"]["items"]
        refs1 = {item["template_operation_ref"] for item in items1}
        refs2 = {item["template_operation_ref"] for item in items2}
        refs3 = {item["template_operation_ref"] for item in items3}
        assert len(items1) == len(refs1) == 20
        assert len(items2) == len(refs2) == 20
        assert len(items3) == len(refs3) == 20
        assert len(refs1 | refs2 | refs3) == 60
        assert len(eval_calls) == 1
        assert cell_columns == []

        # 3. 挂真实工时换算探针：请求 status 分面时 us_to_hours 调用 0 次，请求工时列时有正对照非零调用。
        us_to_hours_calls = []
        orig_us_to_hours = calibration_method.us_to_hours

        def tracked_us_to_hours(us):
            us_to_hours_calls.append(us)
            return orig_us_to_hours(us)

        monkeypatch.setattr(calibration_method, "us_to_hours", tracked_us_to_hours)

        facets = client.get("/api/workbench/v1/calibration/facets/status")
        assert facets.status_code == 200, facets.get_json()
        options = {item["label"]: item["count"] for item in facets.get_json()["data"]["options"]}
        assert options == {"已有建议": 100, "数据不足": 9900}
        assert len(eval_calls) == 1
        assert set(cell_columns) == {"status"} and len(cell_columns) == 10000
        assert us_to_hours_calls == []

        cell_columns.clear()
        old_hours_facets = client.get("/api/workbench/v1/calibration/facets/old_unit_hours")
        assert old_hours_facets.status_code == 200, old_hours_facets.get_json()
        assert len(eval_calls) == 1
        assert set(cell_columns) == {"old_unit_hours"} and len(cell_columns) == 10000
        assert len(us_to_hours_calls) == 10000

        cell_columns.clear()
        us_to_hours_calls.clear()
        suggested_hours_facets = client.get("/api/workbench/v1/calibration/facets/suggested_unit_hours")
        assert suggested_hours_facets.status_code == 200, suggested_hours_facets.get_json()
        assert len(eval_calls) == 1
        assert set(cell_columns) == {"suggested_unit_hours"} and len(cell_columns) == 10000
        assert len(us_to_hours_calls) == 100

        # 4. 带单列筛选列表：复用同一底盘（0 次重算），仅计算被筛选列，仅返回页的 20 条建议换算工时（40 次）！
        cell_columns.clear()
        us_to_hours_calls.clear()
        status_key = next(
            item["key"] for item in facets.get_json()["data"]["options"] if item["label"] == "已有建议"
        )
        filtered = client.get(
            "/api/workbench/v1/calibration",
            query_string={"column_filters": json.dumps({"status": {"mode": "include", "values": [status_key]}})},
        )
        assert filtered.status_code == 200, filtered.get_json()
        assert filtered.get_json()["data"]["page"]["total"] == 100
        assert len(eval_calls) == 1
        assert set(cell_columns) == {"status"} and len(cell_columns) == 10000
        assert len(us_to_hours_calls) == 40
    finally:
        conn.close()


def test_calibration_export_narrow_read_matches_detail_revisions_and_guards_413(lineage_case, monkeypatch):
    """导出二阶段窄读只查筛选命中建议行的选中样本，sample_revision 与详情 100% 一致，且超报工上限先于样本证据查询拒绝 413。"""
    case = lineage_case
    # 新增第二道自制模板并给两道模板各自补齐 5 条完工记录，其中对第一道模板做 1 次更正与追加 1 条报工验证多报工顺序。
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling')")
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2')")
        tpl2_id = case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P1', 2, 'T2', 'Milling', 'internal', 0, 3600000000)"
        ).lastrowid
    tpl1_ref = case.ref("template_operation", str(case.template_id))
    tpl2_ref = case.ref("template_operation", str(tpl2_id))

    t1_op_ids, reports = completed(case, [1, 2, 3, 4, 5], prefix="EXP-T1", version=2)
    # 将首道工序原 10 件 10 工时更正为 6 件 6 工时，再新增一笔 4 件 4 工时完工报工，使 5 个样本的报工版本数为 [2, 1, 1, 1, 1]。
    original = case.report_projection(reports[0]["report_ref"])
    corrected = case.command(
        "correct",
        original.report_ref,
        {
            "completed_quantity": 6,
            "effective_processing_hours": 6.0,
            "actual_end": "2026-09-09T06:00:00",
            "remark": "Export narrow read revision check",
            "original_revision_ref": original.revision_ref,
            "reason": "核对多笔有效报工修订版本顺序",
            "declared_operator": "质检员",
        },
    )["data"]["rows"][0]
    second_report = case.command(
        "create",
        case.task(2, t1_op_ids[0]),
        case.values(
            4,
            effective_processing_hours=4.0,
            actual_start="2026-09-09T06:00:00",
            actual_end="2026-09-09T10:05:00",
        ),
    )["data"]["rows"][0]
    assert corrected["revision_ref"] != original.revision_ref

    # 给第二道模板（seq=2）也补齐 5 条完工记录，验证按筛选范围导出只窄查命中模板的 5 条样本而非全部 10 条。
    t2_op_ids = [
        row[0]
        for row in case.conn.execute(
            "SELECT id FROM BatchOperations WHERE batch_id LIKE 'EXP-T1-%' AND seq = 2 ORDER BY id"
        ).fetchall()
    ]
    assert len(t2_op_ids) == 5
    case.plan(3, t2_op_ids)
    for idx, op_id in enumerate(t2_op_ids):
        start = (datetime(2026, 9, 9, 10, 10, 0) + timedelta(minutes=idx)).isoformat(timespec="seconds")
        end = (datetime(2026, 9, 9, 12, 10, 0) + timedelta(minutes=idx)).isoformat(timespec="seconds")
        case.command(
            "create",
            case.task(3, op_id),
            case.values(10, effective_processing_hours=2.0, actual_start=start, actual_end=end),
        )

    evidence_reads = []
    orig_evidence_rows = WorkbenchCalibrationQueryRepository.selected_sample_evidence_rows

    def tracked_evidence_rows(repo, operation_refs):
        evidence_reads.append(list(operation_refs))
        return orig_evidence_rows(repo, operation_refs)

    monkeypatch.setattr(WorkbenchCalibrationQueryRepository, "selected_sample_evidence_rows", tracked_evidence_rows)

    app = _make_app(lambda: (case.conn, False), clock=lambda: NOW)
    client = app.test_client()

    # 不带 query，让两道模板（Turning 与 Milling，共 10 条样本）同时进入同一份共享底盘，再经内存列筛选只选 Turning。
    op_facets = client.get("/api/workbench/v1/calibration/facets/operation_label")
    assert op_facets.status_code == 200, op_facets.get_json()
    op_options = op_facets.get_json()["data"]["options"]
    assert len(op_options) == 2
    turning_key = next(item["key"] for item in op_options if "Turning" in item["label"])
    col_filters = json.dumps({"operation_label": {"mode": "include", "values": [turning_key]}})

    listing = client.get("/api/workbench/v1/calibration", query_string={"column_filters": col_filters})
    assert listing.status_code == 200, listing.get_json()
    token = listing.get_json()["meta"]["snapshot_ref"]
    assert [row["template_operation_ref"] for row in listing.get_json()["data"]["items"]] == [tpl1_ref]

    detail = client.get(
        f"/api/workbench/v1/calibration/{tpl1_ref}",
        query_string={"column_filters": col_filters, "snapshot_ref": token},
    )
    assert detail.status_code == 200, detail.get_json()
    detailed = detail.get_json()["data"]["suggestion"]
    assert len(detailed["sample_revisions"]) == 5
    assert [len(item["report_revision_refs"]) for item in detailed["sample_revisions"]] == [2, 1, 1, 1, 1]
    assert detailed["sample_revisions"][0]["report_revision_refs"] == [
        corrected["revision_ref"],
        second_report["revision_ref"],
    ]

    exported = client.get(
        "/api/workbench/v1/calibration/export",
        query_string={"column_filters": col_filters, "snapshot_ref": token, "format": "csv"},
    )
    assert exported.status_code == 200, exported.get_json()
    header, *rows = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    assert len(rows) == 1
    assert rows[0][header.index("模板工序编号")] == tpl1_ref
    assert rows[0][header.index("模板数据版本")] == detailed["template_snapshot"]
    exported_revisions_text = rows[0][header.index("完工记录版本")]
    assert exported_revisions_text == canonical_json(detailed["sample_revisions"])
    assert json.loads(exported_revisions_text) == detailed["sample_revisions"]
    # 共享底盘含 2 道模板共 10 条样本；窄读严格只查列筛选命中的 tpl1_ref 5 条样本，不查 tpl2_ref 的 5 条样本！
    assert len(evidence_reads) == 1 and len(evidence_reads[0]) == 5
    assert set(evidence_reads[0]) == set(detailed["sample_refs"])
    assert tpl2_ref not in rows[0][header.index("模板工序编号")]

    # 超 MAX_EXPORT_REPORTS 上限时，在 selected_report_refs 阶段直接拒 413，绝不执行 selected_sample_evidence_rows！
    evidence_reads.clear()
    monkeypatch.setattr(calibration_facts, "MAX_EXPORT_REPORTS", 2)
    refused = client.get(
        "/api/workbench/v1/calibration/export",
        query_string={"column_filters": col_filters, "snapshot_ref": token, "format": "csv"},
    )
    assert refused.status_code == 413
    assert refused.get_json()["error"]["code"] == "export_too_large"
    assert refused.get_json()["error"]["message"] == EXPORT_TOO_LARGE_MESSAGE
    assert evidence_reads == []


def test_calibration_outside_as_of_evaluates_once_and_isolates_concurrent_as_of(lineage_case, monkeypatch):
    """存在 confirmed_finish > as_of 时单次开快照评估即可得到准确结果；不污染共用基础键；
    不同 as_of 的并发冷读不串台，同 as_of 并发冷读正常 Singleflight 合并。"""
    case = lineage_case
    # 5 条在 10:00..10:04 完工，第 6 条在 14:00 完工（max_confirmed_finish = 14:00）。
    completed(case, [1, 2, 3, 4, 5], prefix="EARLY", version=2)
    # 通过真实模板复制建第 6 条，使其具备有效血缘且完工时间在 14:00。
    from tests.workbench.template_lineage_support import create

    late_id = create(case, "LATE-1400")
    case.plan(3, [late_id])
    case.command(
        "create",
        case.task(3, late_id),
        case.values(
            10,
            effective_processing_hours=2.0,
            actual_start="2026-09-09T12:00:00",
            actual_end="2026-09-09T14:00:00",
        ),
    )

    clock_box = {"now": datetime(2026, 9, 9, 12, 0, 0)}
    read_calls = []
    eval_calls = []
    orig_read = WorkbenchCalibrationService.read
    orig_eval = calibration_table_routes.evaluate_calibration

    def tracked_read(svc, query):
        read_calls.append(True)
        return orig_read(svc, query)

    def tracked_eval(rows, *, as_of):
        eval_calls.append(as_of)
        return orig_eval(rows, as_of=as_of)

    monkeypatch.setattr(WorkbenchCalibrationService, "read", tracked_read)
    monkeypatch.setattr(calibration_table_routes, "evaluate_calibration", tracked_eval)

    app = _make_app(lambda: (case.conn, False), clock=lambda: clock_box["now"])
    client = app.test_client()

    # 1. 冷读 as_of = 12:00（早于 14:00）：仅 1 次 read + 1 次 evaluate（消灭二次开快照！），仅计入 5 条早样本。
    early_resp = client.get("/api/workbench/v1/calibration")
    assert early_resp.status_code == 200, early_resp.get_json()
    early_body = early_resp.get_json()
    early_token = early_body["meta"]["snapshot_ref"]
    assert early_body["data"]["items"][0]["sample_count"] == 5
    assert len(read_calls) == 1 and len(eval_calls) == 1

    # 共用基础键未被时间敏感结果污染；同票翻页命中 timed 键（0 次重读重算）。
    cache = get_read_cache(app)
    assert all(key[0] == "calibration_evaluated_at" for key in cache._snapshots)
    early_page = client.get("/api/workbench/v1/calibration", query_string={"page": 1, "snapshot_ref": early_token})
    assert early_page.status_code == 200
    assert early_page.get_json()["data"]["items"][0]["sample_count"] == 5
    assert len(read_calls) == 1 and len(eval_calls) == 1

    # 2. 时钟推进到 15:00（>= 14:00）：评估 1 次得 6 条样本并写入共用基础键；再推进到 16:00 零重算命中基础键！
    clock_box["now"] = datetime(2026, 9, 9, 15, 0, 0)
    after_resp = client.get("/api/workbench/v1/calibration")
    assert after_resp.status_code == 200
    assert after_resp.get_json()["data"]["items"][0]["sample_count"] == 6
    assert len(read_calls) == 2 and len(eval_calls) == 2
    assert any(key[0] == "calibration_evaluated" for key in cache._snapshots)

    clock_box["now"] = datetime(2026, 9, 9, 16, 0, 0)
    later_resp = client.get("/api/workbench/v1/calibration")
    assert later_resp.status_code == 200
    assert later_resp.get_json()["data"]["items"][0]["sample_count"] == 6
    assert len(read_calls) == 2 and len(eval_calls) == 2

    # 3. 即使共用基础键热驻留，用 12:00 旧票仍不会误命中基础键（因为 max_confirmed_finish=14:00 > 12:00），
    #    依然精确返回 5 条样本且命中 timed 键（0 次重算）！
    recheck_early = client.get("/api/workbench/v1/calibration", query_string={"snapshot_ref": early_token})
    assert recheck_early.status_code == 200
    assert recheck_early.get_json()["data"]["items"][0]["sample_count"] == 5
    assert len(read_calls) == 2 and len(eval_calls) == 2

    # 4. 并发冷读：不同 as_of（12:00 vs 15:00）绝不串台！
    db_file = case.conn.execute("PRAGMA database_list").fetchone()[2]
    assert db_file
    case.conn.commit()

    def _connect_readonly():
        c = sqlite3.connect(db_file, timeout=30)
        c.row_factory = sqlite3.Row
        c.create_function("aps_casefold", 1, lambda v: v.casefold() if v is not None else None)
        return c, True

    barrier = Barrier(2)
    concurrent_evals = []

    def barrier_eval(rows, *, as_of):
        concurrent_evals.append(as_of)
        barrier.wait(timeout=5)
        return orig_eval(rows, as_of=as_of)

    monkeypatch.setattr(calibration_table_routes, "evaluate_calibration", barrier_eval)

    # 先签两张不同时间的有效票（同 revisions），再清空缓存同时发起并发冷读。
    token_12 = early_token
    token_15 = after_resp.get_json()["meta"]["snapshot_ref"]
    concurrent_app = _make_app(_connect_readonly, clock=lambda: datetime(2026, 9, 9, 15, 0, 0))
    # 共享已签出的令牌注册表以便两张不同 as_of 的票在同一 app 上并发冷读。
    from web.public_token_registry import _EXTENSION_KEY

    concurrent_app.extensions[_EXTENSION_KEY] = app.extensions[_EXTENSION_KEY]

    def fetch_with_token(tok):
        with concurrent_app.test_client() as tc:
            resp = tc.get("/api/workbench/v1/calibration", query_string={"snapshot_ref": tok})
            assert resp.status_code == 200, resp.get_json()
            return resp.get_json()["data"]["items"][0]["sample_count"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f12 = pool.submit(fetch_with_token, token_12)
        f15 = pool.submit(fetch_with_token, token_15)
        count_12, count_15 = f12.result(), f15.result()

    assert (count_12, count_15) == (5, 6)
    assert len(concurrent_evals) == 2

    # 5. 并发冷读：相同 as_of=12:00 正常 Singleflight 合并（只评估 1 次）！
    concurrent_cache = get_read_cache(concurrent_app)
    concurrent_cache.clear()
    same_evals = []
    leader_inside = Event()
    release_leader = Event()

    def slow_same_eval(rows, *, as_of):
        same_evals.append(as_of)
        leader_inside.set()
        assert release_leader.wait(timeout=5)
        return orig_eval(rows, as_of=as_of)

    monkeypatch.setattr(calibration_table_routes, "evaluate_calibration", slow_same_eval)

    def run_leader():
        return fetch_with_token(token_12)

    def run_waiter():
        assert leader_inside.wait(timeout=5)
        orig_wait = None
        for flight in concurrent_cache._inflight.values():
            orig_wait = flight.event.wait

            def release_on_wait(timeout=None, _orig=orig_wait):
                release_leader.set()
                return _orig(timeout=timeout)

            monkeypatch.setattr(flight.event, "wait", release_on_wait)
        assert orig_wait is not None
        return fetch_with_token(token_12)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_leader = pool.submit(run_leader)
        f_waiter = pool.submit(run_waiter)
        results = [f_leader.result(), f_waiter.result()]

    assert results == [5, 5]
    assert len(same_evals) == 1
