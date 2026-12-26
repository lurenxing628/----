"""校准全候选分块评估/详情分页/目标模板验票与自动备份失败暂停清理的高杠杆实证测试。"""

from __future__ import annotations

import json
import logging
import os
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.backup import MIN_KEEP_BACKUPS
from core.infrastructure.database import get_connection
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration import MAX_SAMPLES
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.system.maintenance import backup_task
from core.services.system.system_maintenance_service import SystemMaintenanceService
from core.services.workbench.execution.production_report_void_dependencies import adopted_quota_impacts
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.system_job_state_repo import SystemJobStateRepository
from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
from tests.workbench.wb_catalog_support import NOW, LedgerCase, current_database, publish_official_plan
from tests.workbench.wb_ledger_support import CALIBRATION_INTENT as INTENT
from tests.workbench.wb_ledger_support import CALIBRATION_KEY as KEY
from tests.workbench.wb_ledger_support import adoption_case as _adoption_case  # noqa: F401
from tests.workbench.wb_ledger_support import calibration_service, completed
from tests.workbench.wb_ledger_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import lineage_case as lineage_case  # noqa: F401
from tests.workbench.wb_ledger_support import ready_adoption_case as ready_adoption_case  # noqa: F401
from web.routes.workbench.calibration import register_calibration_routes
from web.routes.workbench.calibration_adoption import register_calibration_adoption_routes
from web.runtime_host import install_wall_clock


def _make_app(conn, *, clock=lambda: NOW, adoption_enabled: bool = True) -> Flask:
    app = Flask("test-calibration-window-limits")
    app.config.update(
        TESTING=True,
        SECRET_KEY="test-calibration-window-limits",
        WORKBENCH_CALIBRATION_ADOPTION_ENABLED=adoption_enabled,
    )
    install_wall_clock(app, clock)
    bp = Blueprint("test_cal_window", __name__)
    register_calibration_routes(bp)
    register_calibration_adoption_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    return app


def test_pause_lookup_uses_non_correlated_list_subquery(tmp_path):
    conn = current_database(tmp_path / "plan_check.sqlite")
    try:
        repo = WorkbenchCalibrationQueryRepository(conn)
        queries = []
        conn.set_trace_callback(queries.append)
        list(repo.iter_candidate_instance_chunks(["P1"], ["a" * 48]))
        list(repo.iter_template_candidate_chunks("P1", "a" * 48, order_by="bo_id"))
        conn.set_trace_callback(None)
        pause_sqls = [q for q in queries if "OperationExecutionPauses" in q]
        assert len(pause_sqls) == 2
        for sql in pause_sqls:
            plan_lines = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
            plan_text = "\n".join(plan_lines)
            assert "CORRELATED" not in plan_text, plan_text
            assert "LIST SUBQUERY" in plan_text, plan_text
    finally:
        conn.close()


def test_chunked_evaluation_keeps_earlier_eligible_when_recent_20_paused_and_handles_over_20000(tmp_path):
    """最近 20 条全部有效暂停、更早 5 条合格时必须产出建议；超 20000 候选时列表/详情/采用预检均不 413。"""
    conn = current_database(tmp_path / "over_20k.sqlite")
    try:
        with TransactionManager(conn).transaction(begin_immediate=True):
            conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T1', '车削')")
            conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P1', '校准大样本件')")
            conn.execute(
                "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
                "VALUES ('P1', 10, 'T1', '车削', 'internal', 0, 7200000000)"
            )
            tpl_row = conn.execute(
                """SELECT r.ref, r.revision FROM PartOperations o
                   JOIN WorkbenchEntityRefs r ON r.kind='template_operation' AND r.active=1
                        AND r.entity_key=CAST(o.id AS TEXT)"""
            ).fetchone()
            tpl_ref, tpl_rev = tpl_row["ref"], tpl_row["revision"]
            conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M1', '车床1')")
            conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O1', '操作员1')")
            conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T1')")
            conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', 'M1')")
            n_ops = 20005
            conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-BIG', 'P1', ?)", (n_ops,))
            conn.executemany(
                "INSERT INTO BatchOperations(op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
                "VALUES (?, 'B-BIG', ?, 10, 'T1', '车削', 'internal', 0, 7200000000)",
                [(f"OP-{i:05d}", f"PC-{i:05d}") for i in range(n_ops)],
            )
            inst_rows = conn.execute(
                """SELECT bo.id, r.ref FROM BatchOperations bo
                   JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(bo.id AS TEXT)
                   WHERE bo.batch_id='B-BIG'
                   ORDER BY bo.id"""
            ).fetchall()
            inst_refs = [row["ref"] for row in inst_rows]
            assert len(inst_refs) == n_ops

            # 全部关联同一模板：最旧 5 条合格（单件 1.0h），紧邻的 20 条更晚完工但有有效暂停，其余未报工。
            conn.executemany(
                "INSERT INTO WorkbenchTemplateLineageOrigins("
                "lineage_ref, operation_ref, template_operation_ref, template_revision, source_eligible, instance_modified"
                ") VALUES (?, ?, ?, ?, 1, 0)",
                [(f"{i + 1:048x}", ref, tpl_ref, tpl_rev) for i, ref in enumerate(inst_refs)],
            )
        first_25_ids = [row["id"] for row in inst_rows[:25]]
        plan_rows = [
            {
                "op_id": op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds"),
                "end_time": (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds"),
            }
            for idx, op_id in enumerate(first_25_ids)
        ]
        publish_official_plan(conn, 1, plan_rows)
        conn.commit()
        ledger = LedgerCase(conn)
        for idx, op_id in enumerate(first_25_ids):
            start = (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds")
            finish = (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds")
            ledger.command(
                "create",
                ledger.task(1, op_id),
                ledger.values(
                    1,
                    effective_processing_hours=1,
                    actual_start=start,
                    actual_end=finish,
                ),
            )
        with TransactionManager(conn).transaction(begin_immediate=True):
            for idx in range(5, 25):
                op_ref = inst_refs[idx]
                start = (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds")
                finish = (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=idx + 1)).isoformat(timespec="seconds")
                p_req = f"req-pause-cal-00-{idx:04d}"
                pause_ref = f"{0x330000 + idx:048x}"
                conn.execute(
                    "INSERT INTO OperationExecutionPauses("
                    "pause_ref, operation_ref, paused_at, reason, local_operator, declared_operator, "
                    "closed_at, closed_kind, request_key"
                    ") VALUES (?, ?, ?, '设备暂停', 'admin', '班长', ?, 'resumed', ?)",
                    (pause_ref, op_ref, start, finish, p_req),
                )

        app = _make_app(conn)
        client = app.test_client()

        list_resp = client.get("/api/workbench/v1/calibration")
        assert list_resp.status_code == 200, list_resp.get_json()
        list_doc = list_resp.get_json()
        item = list_doc["data"]["items"][0]
        assert item["status"] == "suggested"
        assert item["suggested_unit_hours"] == 1.0
        assert item["sample_count"] == 5
        assert item["eligible_sample_count"] == 5
        assert item["candidate_count"] == n_ops
        assert item["excluded_count"] == n_ops - 5

        snap_ref = list_doc["meta"]["snapshot_ref"]
        detail_resp = client.get(f"/api/workbench/v1/calibration/{tpl_ref}", query_string={"snapshot_ref": snap_ref})
        assert detail_resp.status_code == 200, detail_resp.get_json()
        detail = detail_resp.get_json()["data"]
        assert detail["suggestion"]["status"] == "suggested"
        assert detail["suggestion"]["suggested_unit_hours"] == 1.0
        expected_selected_refs = list(reversed(inst_refs[:5]))
        detail_selected = [s for s in detail["samples"] if s["selected"]]
        assert [s["sample_ref"] for s in detail_selected] == expected_selected_refs
        assert all(s["eligible"] is True and s["selected"] is True for s in detail_selected)
        assert detail["sample_pages"]["selected"]["total"] == 5
        assert detail["sample_pages"]["excluded"]["total"] == n_ops - 5
        assert detail["sample_pages"]["excluded"]["size"] == 10
        assert len(detail["samples"]) == 15  # 5 selected + 10 excluded page 1
        ex_map = {r["code"]: r["count"] for r in detail["suggestion"]["exclusion_reasons"]}
        assert ex_map["operation_paused"] == 20
        assert ex_map["production_reports_missing"] == n_ops - 25

        preview_resp = client.post(f"/api/workbench/v1/calibration/{tpl_ref}/adopt-preview", json={})
        assert preview_resp.status_code == 200, preview_resp.get_json()
        preview = preview_resp.get_json()["data"]
        assert preview["validation"]["can_adopt"] is True
        assert preview["suggestion"]["suggested_unit_hours"] == 1.0
        assert [s["sample_ref"] for s in preview["samples"]] == expected_selected_refs
        assert all(s["eligible"] is True and s["selected"] is True for s in preview["samples"])
    finally:
        conn.close()


def test_detail_dual_group_paging_cross_page_locate_and_lazy_report_history(ready_adoption_case):
    """详情首屏仅返入选+各组第1页且不含宽更正历史；同快照跨页定位与按需取报工历史均受 snapshot_ref 保护。"""
    case = ready_adoption_case
    # 已有 5 条入选，再加 25 条关联样本（20 条入选 + 10 条 outside_recent_20 关联未入选）和 13 条同零件未绑定样本。
    _, extra_reports = completed(case, [2] * 25, prefix="PAGING-LINKED", version=3)
    with TransactionManager(case.conn).transaction():
        case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-UNBOUND', 'P1', 10)")
        case.conn.executemany(
            "INSERT INTO BatchOperations(op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, unit_us) "
            "VALUES (?, 'B-UNBOUND', ?, 1, 'T1', 'Turn', 'internal', 3600000000)",
            [(f"UNB-{i:02d}", f"P{i:02d}") for i in range(13)],
        )
    unbound_refs = [
        row["ref"]
        for row in case.conn.execute(
            """SELECT r.ref FROM BatchOperations bo
               JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(bo.id AS TEXT)
               WHERE bo.batch_id='B-UNBOUND' ORDER BY bo.id"""
        ).fetchall()
    ]
    assert len(unbound_refs) == 13

    # 对一条将会落入 outside_recent_20 的最早报工做一次更正，验证按需历史接口返回 2 条更正链。
    target_report_ref = case.reports[0]["report_ref"]
    target_orig = case.report_projection(target_report_ref)
    case.command(
        "correct",
        target_report_ref,
        {
            "remark": "二页历史核对",
            "original_revision_ref": target_orig.revision_ref,
            "reason": "补充备注",
            "declared_operator": "质检员",
        },
    )
    target_sample_ref = target_orig.operation_ref

    app = _make_app(case.conn)
    client = app.test_client()
    list_doc = client.get("/api/workbench/v1/calibration").get_json()
    snap_ref = list_doc["meta"]["snapshot_ref"]

    # 首屏：excluded_size=4, unbound_size=5 验证双组独立分页与无宽历史。
    p1 = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"snapshot_ref": snap_ref, "excluded_size": 4, "unbound_size": 5},
    )
    assert p1.status_code == 200, p1.get_json()
    d1 = p1.get_json()["data"]
    assert d1["sample_pages"]["selected"]["total"] == MAX_SAMPLES
    assert d1["sample_pages"]["excluded"] == {"number": 1, "size": 4, "total": 10, "pages": 3}
    # ready_adoption_case 自带 1 条未绑定工序 + 新增 13 条 = 14 条未绑定样本
    assert d1["sample_pages"]["unbound"] == {"number": 1, "size": 5, "total": 14, "pages": 3}
    assert len(d1["samples"]) == MAX_SAMPLES + 4 + 5
    # 首屏含活跃报工摘要（保 processing_hours_applicable），不含宽 correction_history。
    selected_with_reports = [s for s in d1["samples"] if s["selected"]]
    assert len(selected_with_reports) == MAX_SAMPLES
    for sample in selected_with_reports:
        assert sample["report_refs"]
        assert [r["report_ref"] for r in sample["reports"]] == sample["report_refs"]
        assert all(
            r["processing_hours_applicable"] is True and "correction_history" not in r for r in sample["reports"]
        )

    # 翻 excluded 第 2 页、unbound 第 3 页：建议与 sample_revisions 不变，且条数精确。
    p2 = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={
            "snapshot_ref": snap_ref,
            "excluded_page": 2,
            "excluded_size": 4,
            "unbound_page": 3,
            "unbound_size": 5,
        },
    )
    assert p2.status_code == 200, p2.get_json()
    d2 = p2.get_json()["data"]
    assert d2["suggestion"] == d1["suggestion"]
    assert d2["sample_pages"]["excluded"]["number"] == 2
    assert d2["sample_pages"]["unbound"]["number"] == 3
    excl_p2 = [s for s in d2["samples"] if s["template_operation_ref"] is not None and not s["selected"]]
    unb_p3 = [s for s in d2["samples"] if s["template_operation_ref"] is None]
    assert len(excl_p2) == 4 and len(unb_p3) == 4

    # 同快照跨页定位：定位第 12 条未绑定样本（应自动跳到 unbound 第 3 页），定位不存在样本返回 located=None。
    locate_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"snapshot_ref": snap_ref, "unbound_size": 5, "sample_ref": unbound_refs[11]},
    )
    assert locate_resp.status_code == 200, locate_resp.get_json()
    loc_data = locate_resp.get_json()["data"]
    assert loc_data["sample_pages"]["located"] == {"sample_ref": unbound_refs[11], "group": "unbound", "page": 3}
    assert any(s["sample_ref"] == unbound_refs[11] for s in loc_data["samples"])

    missing_ref = "f" * 48
    miss_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"snapshot_ref": snap_ref, "sample_ref": missing_ref},
    )
    assert miss_resp.status_code == 200
    assert miss_resp.get_json()["data"]["sample_pages"]["checked_sample_ref"] == missing_ref
    assert miss_resp.get_json()["data"]["sample_pages"]["located"] is None

    # 按需获取单条样本逐次报工宽历史：应含 2 次版本记录（create + correct）。
    hist_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}/samples/{target_sample_ref}/reports",
        query_string={"snapshot_ref": snap_ref},
    )
    assert hist_resp.status_code == 200, hist_resp.get_json()
    hist_reports = hist_resp.get_json()["data"]["reports"]
    assert len(hist_reports) == 1
    assert [rev["action"] for rev in hist_reports[0]["correction_history"]] == ["create", "correct"]

    # 发生新报工推进台账版本后，同票翻页和按需历史均返回 409 snapshot_stale。
    completed(case, [3], prefix="STALE-TRIGGER", version=4)
    stale_page = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"snapshot_ref": snap_ref, "excluded_page": 2},
    )
    stale_hist = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}/samples/{target_sample_ref}/reports",
        query_string={"snapshot_ref": snap_ref},
    )
    assert stale_page.status_code == 409 and stale_page.get_json()["error"]["code"] == "snapshot_stale"
    assert stale_hist.status_code == 409 and stale_hist.get_json()["error"]["code"] == "snapshot_stale"


def test_adoption_ticket_binds_target_template_digest_and_ignores_unrelated_part_reports(ready_adoption_case):
    """采用写票增量绑定目标模板候选摘要（无明文 source_revisions 大数组）；无关零件报工不废票，同零件未绑定变化 409 stale_write。"""
    case = ready_adoption_case
    # 建一个无关零件 P2 及其工序，和一个同零件 P1 未绑定工序。
    with TransactionManager(case.conn).transaction():
        case.conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P2', '无关零件')")
        case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-OTHER', 'P2', 10)")
        other_op_id = case.conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('B-OTHER_01', 'B-OTHER', 1, 'T1', 'Turn', 'internal', 0, 3600000000)"
        ).lastrowid
        case.conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-P1-UNB', 'P1', 10)")
        unb_op_id = case.conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('B-P1-UNB_01', 'B-P1-UNB', 1, 'T1', 'Turn', 'internal', 0, 3600000000)"
        ).lastrowid
    publish_official_plan(
        case.conn,
        4,
        [
            {
                "op_id": other_op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": unb_op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
        ],
    )
    case.conn.commit()

    svc = calibration_service(case.conn)
    preview1 = svc.preview(case.template_ref)
    token1 = preview1["write_context"]["write_token"]

    # 1) 同零件未绑定工序新增报工 → 目标模板候选摘要变化 → 409 stale_write。
    case.command("create", case.task(4, unb_op_id), case.values(5, effective_processing_hours=1.5))
    with pytest.raises(WorkbenchCommandRejected) as stale_unb:
        svc.confirm(case.template_ref, token1, KEY + "-unb", INTENT)
    assert (stale_unb.value.code, stale_unb.value.status) == ("stale_write", 409)

    # 2) 重新预检后，无关零件 P2 新增报工 → 目标模板摘要不变 → 确认仍成功，且采用依据紧凑并保留顶层 samples[].report_refs。
    preview2 = svc.preview(case.template_ref)
    token2 = preview2["write_context"]["write_token"]
    case.command("create", case.task(4, other_op_id), case.values(10, effective_processing_hours=1.5))
    result = svc.confirm(case.template_ref, token2, KEY + "-ok", INTENT)
    assert result["result"] == "committed"

    archived = json.loads(case.conn.execute("SELECT evidence_json FROM WorkbenchCalibrationAdoptions").fetchone()[0])
    snap = archived["snapshot"]
    assert snap["schema_version"] == 3
    assert "source_revisions" not in snap
    assert snap["candidate_digest"]["algorithm"] == "sha256"
    assert len(snap["candidate_digest"]["digest"]) == 64
    assert snap["candidate_digest"]["linked_count"] == 5
    assert snap["candidate_digest"]["unbound_count"] == 2
    assert len(archived["samples"]) == 5
    first = archived["samples"][0]
    impacts = adopted_quota_impacts(case.conn, first["report_refs"][0], first["sample_ref"])
    assert [row["adoption_ref"] for row in impacts] == [result["data"]["adoption_ref"]]


def test_auto_backup_failure_pauses_cleanup_state_matrix(db_path, tmp_path, monkeypatch, caplog):
    """验证 §4.2 自动备份失败暂停清理状态矩阵：失败后静默跳过且不进维护窗、日志清理独立、关闭放行、恢复成功后当轮放行。"""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    base_now = datetime(2026, 12, 26, 10, 0, 0)
    old_ts = (base_now - timedelta(days=30)).timestamp()
    for idx in range(MIN_KEEP_BACKUPS + 3):
        fp = backup_dir / f"aps_backup_2025010{idx}_000000_auto.db"
        fp.write_bytes(b"backup")
        os.utime(fp, (old_ts, old_ts))

    current_time = [base_now]

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current_time[0]

        @classmethod
        def utcnow(cls):
            return current_time[0]

    monkeypatch.setattr("core.services.system.system_maintenance_service.datetime", _FakeDateTime)
    monkeypatch.setattr("core.services.system.maintenance.cleanup_task.datetime", _FakeDateTime)

    with closing(get_connection(db_path)) as conn, conn:
        repo = SystemConfigRepository(conn)
        repo.set("auto_backup_enabled", "yes")
        repo.set("auto_backup_interval_minutes", "60")
        repo.set("auto_backup_cleanup_enabled", "yes")
        repo.set("auto_backup_cleanup_interval_minutes", "10")
        repo.set("auto_backup_keep_days", "7")
        repo.set("auto_log_cleanup_enabled", "yes")
        repo.set("auto_log_cleanup_interval_minutes", "10")
        repo.set("auto_log_cleanup_keep_days", "1")
        conn.executemany(
            "INSERT INTO OperationLogs(log_time, log_level, module, action) VALUES (?, 'INFO', 'system', 'old')",
            [("2020-01-01 00:00:00",) for _ in range(65)],
        )

    logger = logging.getLogger("tests.backup_failure_pause_matrix")
    window_entries = []

    @contextmanager
    def _track_window():
        window_entries.append(current_time[0])
        yield
        if len(window_entries) == 1:
            with closing(get_connection(db_path)) as check_conn:
                assert SystemMaintenanceService.JOB_AUTO_RECEIPT_CLEANUP not in {
                    item.job_key for item in SystemJobStateRepository(check_conn).list_all()
                }

    # 1) 首次到期备份失败 → 当轮跳过备份清理、记 1 条暂停告警、不推进清理作业时间；操作日志清理照常独立运行。
    monkeypatch.setattr(
        backup_task.BackupManager, "backup", lambda self, suffix="auto": (_ for _ in ()).throw(OSError("disk full"))
    )
    with closing(get_connection(db_path)) as conn:
        with caplog.at_level(logging.WARNING, logger=logger.name):
            SystemMaintenanceService.run_if_due(
                conn,
                db_path=db_path,
                backup_dir=str(backup_dir),
                backup_keep_days_default=60,
                logger=logger,
                op_logger=OperationLogger(conn, logger=logger),
                admission_window=_track_window,
            )
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3
        job_map = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        assert SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP not in job_map
        assert SystemMaintenanceService.JOB_AUTO_LOG_CLEANUP in job_map
        assert SystemMaintenanceService.JOB_AUTO_RECEIPT_CLEANUP in job_map
        receipt_job = job_map[SystemMaintenanceService.JOB_AUTO_RECEIPT_CLEANUP]
        assert receipt_job.last_run_detail is not None
        receipt_detail = json.loads(receipt_job.last_run_detail)
        assert receipt_detail["status"] == "skipped" and receipt_detail["deleted_count"] == 0
        assert "error" not in receipt_detail
        assert conn.execute("SELECT COUNT(*) FROM OperationLogs").fetchone()[0] < 65
        assert len(window_entries) == 1
        pause_warnings_after_round1 = caplog.text.count("reason=auto_backup_failed_this_round")
        assert pause_warnings_after_round1 == 1

        # 2) 11 秒后再次检查（备份未到期、日志清理未到期、备份清理到期但被历史失败暂停）→ 预判直接过滤，0 进维护窗、0 刷屏、0 删备份。
        current_time[0] = base_now + timedelta(seconds=11)
        with caplog.at_level(logging.WARNING, logger=logger.name):
            SystemMaintenanceService.run_if_due(
                conn,
                db_path=db_path,
                backup_dir=str(backup_dir),
                backup_keep_days_default=60,
                logger=logger,
                op_logger=OperationLogger(conn, logger=logger),
                admission_window=_track_window,
            )
        assert len(window_entries) == 1
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3
        assert caplog.text.count("reason=auto_backup_failed_this_round") == pause_warnings_after_round1

        # 3) 关闭自动备份再重新开启（仍留上次失败记录、未到期）→ 仍暂停备份清理；合法关闭（"no"）→ 放行清理。
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "no")
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "yes")
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=_track_window,
        )
        assert len(window_entries) == 1
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS + 3

        # 合法关闭 auto_backup_enabled="no"：备份清理立刻放行并保留最近 MIN_KEEP_BACKUPS 份。
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "no")
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=_track_window,
        )
        assert len(window_entries) == 2
        assert len(list(backup_dir.glob("aps_backup_*.db"))) == MIN_KEEP_BACKUPS

        # 4) 重新开启自动备份 + 新增过期旧备份 + 间隔到期后备份恢复成功（partial 算成功落地）→ 当轮同时放行清理！
        extra_old = backup_dir / "aps_backup_20240101_000000_auto.db"
        extra_old.write_bytes(b"old")
        os.utime(extra_old, (old_ts, old_ts))
        with conn:
            SystemConfigRepository(conn).set("auto_backup_enabled", "yes")
        current_time[0] = base_now + timedelta(minutes=61)

        def _ok_backup(self, suffix="auto"):
            out = os.path.join(self.backup_dir, f"aps_backup_20261226_110100_{suffix}.db")
            with open(out, "wb") as fh:
                fh.write(b"new-good-backup")
            now_ts = current_time[0].timestamp()
            os.utime(out, (now_ts, now_ts))
            return out

        real_stat = os.stat
        stat_failed_once = [False]

        def _stat_fail_only_new_backup(path, *args, **kwargs):
            if str(path).endswith("aps_backup_20261226_110100_auto.db") and not stat_failed_once[0]:
                stat_failed_once[0] = True
                raise OSError("stat transient")
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(backup_task.BackupManager, "backup", _ok_backup)
        monkeypatch.setattr(backup_task.os, "stat", _stat_fail_only_new_backup)
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=nullcontext,
        )
        assert not extra_old.exists()
        assert (backup_dir / "aps_backup_20261226_110100_auto.db").exists()
        jobs_after_partial = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        st = jobs_after_partial.get(SystemMaintenanceService.JOB_AUTO_BACKUP)
        cleanup_st = jobs_after_partial.get(SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP)
        assert st is not None and st.last_run_detail is not None
        assert cleanup_st is not None
        assert json.loads(st.last_run_detail)["status"] == "partial"

        # 5) partial 落地后推进 11 分钟（备份未到期、清理到期）→ 历史成功判定放行清理，删掉超出保底数的最旧过期备份。
        next_old = backup_dir / "aps_backup_20230101_000000_auto.db"
        next_old.write_bytes(b"oldest")
        os.utime(next_old, (old_ts, old_ts))
        current_time[0] = base_now + timedelta(minutes=72)
        SystemMaintenanceService.run_if_due(
            conn,
            db_path=db_path,
            backup_dir=str(backup_dir),
            backup_keep_days_default=60,
            logger=logger,
            op_logger=OperationLogger(conn, logger=logger),
            admission_window=nullcontext,
        )
        assert not next_old.exists()
        jobs_after_next = {item.job_key: item for item in SystemJobStateRepository(conn).list_all()}
        assert jobs_after_next[SystemMaintenanceService.JOB_AUTO_BACKUP].last_run_time == st.last_run_time
        assert (
            jobs_after_next[SystemMaintenanceService.JOB_AUTO_BACKUP_CLEANUP].last_run_time != cleanup_st.last_run_time
        )
