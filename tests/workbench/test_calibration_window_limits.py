"""校准全候选分块评估、详情分页与目标模板验票的高杠杆实证测试。"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration import MAX_SAMPLES
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.calibration.service import WorkbenchCalibrationService
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.execution.production_report_void_dependencies import adopted_quota_impacts
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from tests.workbench.wb_catalog_support import NOW, LedgerCase, current_database, publish_official_plan
from tests.workbench.wb_ledger_support import CALIBRATION_INTENT as INTENT
from tests.workbench.wb_ledger_support import CALIBRATION_KEY as KEY
from tests.workbench.wb_ledger_support import adoption_case as _adoption_case  # noqa: F401
from tests.workbench.wb_ledger_support import calibration_service, completed
from tests.workbench.wb_ledger_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.wb_ledger_support import lineage_case as lineage_case  # noqa: F401
from tests.workbench.wb_ledger_support import ready_adoption_case as ready_adoption_case  # noqa: F401
from web.read_cache import DEFAULT_MAX_SNAPSHOT_SLOTS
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


def test_chunked_evaluation_keeps_earlier_eligible_when_recent_20_paused_and_handles_over_20000(tmp_path):
    """覆盖合法暂停四态（cancelled 入选；resumed/completed 及真实未完工未关闭暂停均按 operation_paused 排除）及超 20000 候选无 413。"""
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
            conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B-BIG', 'P1', 1)")
            conn.executemany(
                "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
                "VALUES (?, 'B-BIG', ?, 'T1', '车削', 'internal', 0, 7200000000)",
                [(f"OP-{i:05d}", i + 1) for i in range(n_ops)],
            )
            inst_rows = conn.execute(
                """SELECT bo.id, r.ref FROM BatchOperations bo
                   JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(bo.id AS TEXT)
                   WHERE bo.batch_id='B-BIG'
                   ORDER BY bo.id"""
            ).fetchall()
            inst_refs = [row["ref"] for row in inst_rows]
            assert len(inst_refs) == n_ops

            # 全部关联同一模板：最旧 5 条合格（含 1 条已取消暂停），紧邻 20 条更晚完工但有有效暂停，
            # 第 26 条真实报 0 件未完工并经暂停服务登记未关闭暂停，其余未报工。
            conn.executemany(
                "INSERT INTO WorkbenchTemplateLineageOrigins("
                "lineage_ref, operation_ref, template_operation_ref, template_revision, source_eligible, instance_modified"
                ") VALUES (?, ?, ?, ?, 1, 0)",
                [(f"{i + 1:048x}", ref, tpl_ref, tpl_rev) for i, ref in enumerate(inst_refs)],
            )
        first_26_ids = [row["id"] for row in inst_rows[:26]]
        plan_rows = [
            {
                "op_id": op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(
                    timespec="seconds"
                ),
                "end_time": (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(
                    timespec="seconds"
                ),
            }
            for idx, op_id in enumerate(first_26_ids)
        ]
        publish_official_plan(conn, 1, plan_rows)
        conn.commit()
        ledger = LedgerCase(conn)
        for idx, op_id in enumerate(first_26_ids[:25]):
            start = (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(timespec="seconds")
            finish = (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(timespec="seconds")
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
        # idx=25：真实开工报 0 件（未完工）后经正式暂停服务登记未关闭暂停（closed_kind IS NULL）。
        open_pause_idx = 25
        open_pause_op_id = first_26_ids[open_pause_idx]
        open_pause_ref = inst_refs[open_pause_idx]
        open_pause_start = (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=(open_pause_idx + 1) * 2)).isoformat(
            timespec="seconds"
        )
        open_pause_task_ref = ledger.task(1, open_pause_op_id)
        ledger.command(
            "create",
            open_pause_task_ref,
            {"actual_start": open_pause_start, "completed_quantity": 0},
        )
        progress = WorkbenchExecutionProgressService(conn, clock=lambda: NOW, actor_provider=lambda: "admin")
        pause_res = progress.register_pause(
            open_pause_ref,
            {
                "task_ref": open_pause_task_ref,
                "execution_state": "started",
                "previous_estimated_finish_at": None,
                "reason": "未完工设备暂停",
                "declared_operator": "班长",
            },
            request_key="req-pause-cal-open-0025",
        )
        assert pause_res["result"] == "committed"
        open_pause_row = conn.execute(
            "SELECT closed_kind FROM OperationExecutionPauses WHERE operation_ref = ?",
            (open_pause_ref,),
        ).fetchone()
        assert open_pause_row is not None and open_pause_row["closed_kind"] is None

        with TransactionManager(conn).transaction(begin_immediate=True):
            # 已完工工序的合法已关闭暂停对照：idx=4 为 cancelled（已取消暂停，必须仍属合格入选）；
            # idx=5..11 为 resumed（7 条）、idx=12..24 为 completed（13 条），共 20 条较晚完工有效暂停均须排除。
            pause_specs = [
                (4, "cancelled"),
                *((idx, "resumed") for idx in range(5, 12)),
                *((idx, "completed") for idx in range(12, 25)),
            ]
            for idx, closed_kind in pause_specs:
                op_ref = inst_refs[idx]
                start = (datetime(2026, 9, 1, 6, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(timespec="seconds")
                finish = (datetime(2026, 9, 1, 8, 0, 0) + timedelta(hours=(idx + 1) * 2)).isoformat(timespec="seconds")
                p_req = f"req-pause-cal-00-{idx:04d}"
                pause_ref = f"{0x330000 + idx:048x}"
                conn.execute(
                    "INSERT INTO OperationExecutionPauses("
                    "pause_ref, operation_ref, paused_at, reason, local_operator, declared_operator, "
                    "closed_at, closed_kind, request_key"
                    ") VALUES (?, ?, ?, '设备暂停', 'admin', '班长', ?, ?, ?)",
                    (pause_ref, op_ref, start, finish, closed_kind, p_req),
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

        snap_ref = {"as_of": list_doc["meta"]["as_of"], "source_stamp": list_doc["meta"]["source_stamp"]}
        detail_resp = client.get(f"/api/workbench/v1/calibration/{tpl_ref}", query_string={**snap_ref})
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
        assert ex_map["operation_paused"] == 21
        assert ex_map["operation_not_complete"] == 1
        assert ex_map["production_reports_missing"] == n_ops - 26

        # 逐条核实合法暂停四态：cancelled(idx=4) 留在服务端入选结果；resumed(idx=5)/completed(idx=12) 仅因
        # operation_paused 排除；未完工未关闭暂停(idx=25) 同时含 operation_not_complete 与 operation_paused。
        assert any(s["sample_ref"] == inst_refs[4] and s["eligible"] is True for s in detail_selected)
        for paused_ref in (inst_refs[5], inst_refs[12]):
            loc_resp = client.get(
                f"/api/workbench/v1/calibration/{tpl_ref}",
                query_string={**snap_ref, "sample_ref": paused_ref},
            )
            assert loc_resp.status_code == 200, loc_resp.get_json()
            loc_sample = next(s for s in loc_resp.get_json()["data"]["samples"] if s["sample_ref"] == paused_ref)
            assert loc_sample["eligible"] is False and loc_sample["selected"] is False
            assert [r["code"] for r in loc_sample["exclusion_reasons"]] == ["operation_paused"]

        open_loc_resp = client.get(
            f"/api/workbench/v1/calibration/{tpl_ref}",
            query_string={**snap_ref, "sample_ref": open_pause_ref},
        )
        assert open_loc_resp.status_code == 200, open_loc_resp.get_json()
        open_loc_sample = next(
            s for s in open_loc_resp.get_json()["data"]["samples"] if s["sample_ref"] == open_pause_ref
        )
        assert open_loc_sample["eligible"] is False and open_loc_sample["selected"] is False
        open_reason_codes = {r["code"] for r in open_loc_sample["exclusion_reasons"]}
        assert {"operation_not_complete", "operation_paused"} <= open_reason_codes

        preview_resp = client.post(f"/api/workbench/v1/calibration/{tpl_ref}/adopt-preview", json={})
        assert preview_resp.status_code == 200, preview_resp.get_json()
        preview = preview_resp.get_json()["data"]
        assert preview["validation"]["can_adopt"] is True
        assert preview["suggestion"]["suggested_unit_hours"] == 1.0
        assert [s["sample_ref"] for s in preview["samples"]] == expected_selected_refs
        assert all(s["eligible"] is True and s["selected"] is True for s in preview["samples"])
    finally:
        conn.close()


def _create_template_linked_op(conn, *, part_no: str, batch_id: str, seq: int) -> int:
    """Create one batch with a real template-lineage row for ``(part_no, seq)`` via TemplateLineageWriter."""
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES (?, ?, 10)", (batch_id, part_no))
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=NOW.date().isoformat())).load()
        rows = [
            r
            for r in facts["PartOperations"]
            if r["part_no"] == part_no and r["status"] == "active" and r["seq"] == seq
        ]
        assert len(rows) == 1
        groups = {r["group_id"]: r for r in facts["ExternalGroups"] if r["part_no"] == part_no}
        copied = writer.copy_prepared_templates(
            [TemplateCopyTarget(batch_id, writer.prepare_templates(rows, facts=facts, groups=groups))]
        )
    (op_id,) = copied[batch_id].values()
    return op_id


def test_detail_dual_group_paging_cross_page_locate_and_lazy_report_history(ready_adoption_case, monkeypatch):
    """详情首屏仅返入选+已关联剔除第1页且不含 reports；同零件其他真实模板工序严格隔离；同快照跨页定位（含第 2 页）、提前 404 与按需取报工历史均受保护。"""
    case = ready_adoption_case
    # 已有 5 条入选，再加 25 条关联样本（20 条入选 + 10 条 outside_recent_20 关联未入选）和同零件另一真实模板（seq=2）的 3 条关联样本（须与 seq=1 严格隔离）。
    _, _extra_reports = completed(case, [2] * 25, prefix="PAGING-LINKED", version=3)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P1', 2, 'T1', 'Turn2', 'internal', 0, 3600000000)"
        )
        settle_part_workflows(case.conn, ["P1"], now=NOW)
    for idx in range(3):
        _create_template_linked_op(case.conn, part_no="P1", batch_id=f"B-OTHER-TPL-{idx:02d}", seq=2)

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
    assert "source_constraints" not in list_doc["data"]
    snap_ref = {"as_of": list_doc["meta"]["as_of"], "source_stamp": list_doc["meta"]["source_stamp"]}

    # 退役参数 unbound_page / unbound_size 被拒绝。
    retired = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**snap_ref, "unbound_size": 5},
    )
    assert retired.status_code == 400

    # 首屏：excluded_size=4 验证双组（selected + excluded）分页、无 unbound 组且首屏无 reports。
    p1 = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**snap_ref, "excluded_size": 4},
    )
    assert p1.status_code == 200, p1.get_json()
    d1 = p1.get_json()["data"]
    assert "source_constraints" not in d1
    assert "unbound" not in d1["sample_pages"]
    assert d1["sample_pages"]["selected"]["total"] == MAX_SAMPLES
    assert d1["sample_pages"]["excluded"] == {"number": 1, "size": 4, "total": 10, "pages": 3}
    assert len(d1["samples"]) == MAX_SAMPLES + 4
    # U10/F14：首屏保留 report_refs 供前端按需拉取，绝不内联未消费的 reports。
    assert all("reports" not in sample for sample in d1["samples"])
    selected_with_reports = [s for s in d1["samples"] if s["selected"]]
    assert len(selected_with_reports) == MAX_SAMPLES
    assert all(sample["report_refs"] for sample in selected_with_reports)

    # 翻 excluded 第 2 页：建议与 sample_revisions 不变，且条数精确。
    p2 = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={
            **snap_ref,
            "excluded_page": 2,
            "excluded_size": 4,
        },
    )
    assert p2.status_code == 200, p2.get_json()
    d2 = p2.get_json()["data"]
    assert d2["suggestion"] == d1["suggestion"]
    assert d2["sample_pages"]["excluded"]["number"] == 2
    excl_p2 = [s for s in d2["samples"] if not s["selected"]]
    assert len(excl_p2) == 4 and all("reports" not in s for s in excl_p2)

    # 同快照跨页定位：从真实第 2 页取目标，先证第 1 页不含它，不传 excluded_page 定位必须跳到第 2 页且返回一致页面（能击杀恒返第 1 页变异）。
    excl_p1 = [s for s in d1["samples"] if not s["selected"]]
    target_p2_ref = excl_p2[0]["sample_ref"]
    assert target_p2_ref not in {s["sample_ref"] for s in excl_p1}
    locate_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**snap_ref, "excluded_size": 4, "sample_ref": target_p2_ref},
    )
    assert locate_resp.status_code == 200, locate_resp.get_json()
    loc_data = locate_resp.get_json()["data"]
    assert loc_data["sample_pages"]["located"] == {"sample_ref": target_p2_ref, "group": "excluded", "page": 2}
    assert loc_data["sample_pages"]["excluded"]["number"] == 2
    assert any(s["sample_ref"] == target_p2_ref for s in loc_data["samples"])
    assert [s["sample_ref"] for s in loc_data["samples"] if not s["selected"]] == [s["sample_ref"] for s in excl_p2]

    missing_ref = "f" * 48
    miss_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**snap_ref, "sample_ref": missing_ref},
    )
    assert miss_resp.status_code == 200
    assert miss_resp.get_json()["data"]["sample_pages"]["checked_sample_ref"] == missing_ref
    assert miss_resp.get_json()["data"]["sample_pages"]["located"] is None

    # U10/F14：建议不命中筛选条件时在读台账前提前 404，0 次调用 ExecutionLedgerService.load。
    filtered_list = client.get("/api/workbench/v1/calibration", query_string={"status": "insufficient_data"}).get_json()
    filtered_snap = {"as_of": filtered_list["meta"]["as_of"], "source_stamp": filtered_list["meta"]["source_stamp"]}
    ledger_loads = []
    real_load = ExecutionLedgerService.load

    def spy_load(self, *args, **kwargs):
        ledger_loads.append(args)
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(ExecutionLedgerService, "load", spy_load)
    out_of_filter = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**filtered_snap, "status": "insufficient_data"},
    )
    assert out_of_filter.status_code == 404
    assert out_of_filter.get_json()["error"]["code"] == "entity_not_found"
    assert ledger_loads == []
    monkeypatch.undo()

    # 按需获取单条样本逐次报工宽历史：应含 2 次版本记录（create + correct）与 processing_hours_applicable。
    hist_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}/samples/{target_sample_ref}/reports",
        query_string={**snap_ref},
    )
    assert hist_resp.status_code == 200, hist_resp.get_json()
    hist_reports = hist_resp.get_json()["data"]["reports"]
    assert len(hist_reports) == 1
    assert hist_reports[0]["processing_hours_applicable"] is True
    assert [rev["action"] for rev in hist_reports[0]["correction_history"]] == ["create", "correct"]

    # 发生新报工推进台账版本后，同票翻页和按需历史均返回 409 snapshot_stale。
    completed(case, [3], prefix="STALE-TRIGGER", version=4)
    stale_page = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={**snap_ref, "excluded_page": 2},
    )
    stale_hist = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}/samples/{target_sample_ref}/reports",
        query_string={**snap_ref},
    )
    assert stale_page.status_code == 409 and stale_page.get_json()["error"]["code"] == "snapshot_stale"
    assert stale_hist.status_code == 409 and stale_hist.get_json()["error"]["code"] == "snapshot_stale"


def test_adoption_ticket_binds_target_template_digest_and_ignores_unrelated_part_reports(ready_adoption_case):
    """采用写票增量绑定目标模板已关联候选摘要：同零件其他真实模板与无关零件真实模板报工均不废票，目标模板关联样本变更 409 stale_write。"""
    case = ready_adoption_case
    # 建一个无关零件 P2 及其真实模板（seq=1），和同零件 P1 的第二个真实模板（seq=2），均经真实模板溯源建批。
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        case.conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P2', '无关零件')")
        case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P2', 1, 'T1', 'Turn', 'internal', 0, 3600000000)"
        )
        case.conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us) "
            "VALUES ('P1', 2, 'T1', 'Turn2', 'internal', 0, 3600000000)"
        )
        settle_part_workflows(case.conn, ["P1", "P2"], now=NOW)
    other_op_id = _create_template_linked_op(case.conn, part_no="P2", batch_id="B-OTHER", seq=1)
    other_tpl_op_id = _create_template_linked_op(case.conn, part_no="P1", batch_id="B-P1-OTHER-TPL", seq=2)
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
                "op_id": other_tpl_op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
        ],
    )
    case.conn.commit()

    svc = calibration_service(case.conn)

    # 1) 同零件其他真实模板工序与无关零件 P2 新增报工 → 目标模板已关联候选摘要不变 → 确认仍成功，且采用依据无 unbound_count / source_constraints。
    preview1 = svc.preview(case.template_ref)
    preview_ref1 = preview1["preview_ref"]
    case.command("create", case.task(4, other_tpl_op_id), case.values(5, effective_processing_hours=1.5))
    case.command("create", case.task(4, other_op_id), case.values(10, effective_processing_hours=1.5))
    result = svc.confirm(case.template_ref, KEY + "-ok", {"preview_ref": preview_ref1, **INTENT})
    assert result["result"] == "committed"

    archived = json.loads(case.conn.execute("SELECT evidence_json FROM WorkbenchCalibrationAdoptions").fetchone()[0])
    snap = archived["snapshot"]
    assert snap["schema_version"] == 3
    assert "source_revisions" not in snap
    assert "source_constraints" not in snap
    assert snap["candidate_digest"]["algorithm"] == "sha256"
    assert len(snap["candidate_digest"]["digest"]) == 64
    assert snap["candidate_digest"]["linked_count"] == 5
    assert "unbound_count" not in snap["candidate_digest"]
    assert len(archived["samples"]) == 5
    first = archived["samples"][0]
    impacts = adopted_quota_impacts(case.conn, first["report_refs"][0], first["sample_ref"])
    assert [row["adoption_ref"] for row in impacts] == [result["data"]["adoption_ref"]]

    # 2) 新版本上已关联样本发生报工变更 → 目标模板候选摘要变化 → 409 stale_write。
    completed(case, [2] * 5, prefix="LINKED-V2", version=5)
    preview_stale = svc.preview(case.template_ref)
    stale_preview_ref = preview_stale["preview_ref"]
    completed(case, [2], prefix="LINKED-STALE", version=6)
    with pytest.raises(WorkbenchCommandRejected) as stale_linked:
        svc.confirm(case.template_ref, KEY + "-linked-stale", {"preview_ref": stale_preview_ref, **INTENT})
    assert (stale_linked.value.code, stale_linked.value.status) == ("stale_write", 409)


def test_future_confirmed_finish_uses_wave_only_zero_slot_then_caches_after_clock_advances(
    ready_adoption_case, monkeypatch
):
    """未来报工样本（confirmed_finish > as_of）走 wave_only 0 槽，等时（<=）入槽复读热命中，早时刻 CSV 仍 5 条且不驱逐晚时刻缓存。"""
    case = ready_adoption_case
    future_op_id = _create_template_linked_op(case.conn, part_no="P1", batch_id="B-FUTURE-01", seq=1)
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": future_op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T10:00:00",
            }
        ],
    )
    case.conn.commit()
    future_finish = datetime(2026, 9, 10, 10, 0, 0)
    res = case.command(
        "create",
        case.task(3, future_op_id),
        case.values(
            10,
            effective_processing_hours=2.0,
            actual_start="2026-09-10T08:00:00",
            actual_end=future_finish.isoformat(timespec="seconds"),
        ),
    )
    assert res["result"] == "committed", res

    clock_now = [datetime(2026, 9, 10, 9, 0, 0)]
    app = _make_app(case.conn, clock=lambda: clock_now[0])
    client = app.test_client()

    read_calls = 0
    original_read = WorkbenchCalibrationService.read

    def spy_read(self, *args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(WorkbenchCalibrationService, "read", spy_read)

    # 预热 24 个不同合法无匹配查询，填满全部快照槽
    filler_queries = [f"NO-MATCH-SLOT-{idx:02d}" for idx in range(DEFAULT_MAX_SNAPSHOT_SLOTS)]
    for q in filler_queries:
        warm_resp = client.get("/api/workbench/v1/calibration", query_string={"query": q})
        assert warm_resp.status_code == 200 and warm_resp.get_json()["data"]["items"] == []
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS

    # 1) 09:00 早于未来样本 confirmed_finish（10:00）：返 5 条可用、1 条剔除；wave_only 0 槽不挤掉 24 个已驻留查询
    before_resp = client.get("/api/workbench/v1/calibration")
    assert before_resp.status_code == 200, before_resp.get_json()
    before_doc = before_resp.get_json()
    before_item = before_doc["data"]["items"][0]
    assert before_item["sample_count"] == 5
    assert before_item["candidate_count"] == 6
    assert before_item["excluded_count"] == 1
    before_as_of = before_doc["meta"]["as_of"]
    before_stamp = before_doc["meta"]["source_stamp"]
    before_detail_resp = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"as_of": before_as_of, "source_stamp": before_stamp},
    )
    assert before_detail_resp.status_code == 200, before_detail_resp.get_json()
    assert any(
        r["code"] == "outside_as_of" and r["count"] == 1
        for r in before_detail_resp.get_json()["data"]["suggestion"]["exclusion_reasons"]
    )
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 1

    for q in filler_queries:
        replay_resp = client.get("/api/workbench/v1/calibration", query_string={"query": q})
        assert replay_resp.status_code == 200 and replay_resp.get_json()["data"]["items"] == []
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 1

    # 2) 时钟推进到 10:00 整（== confirmed_finish）：样本生效得 6 条，正式入槽（挤掉最老槽位 Q0）
    clock_now[0] = future_finish
    at_finish_resp = client.get("/api/workbench/v1/calibration")
    assert at_finish_resp.status_code == 200, at_finish_resp.get_json()
    at_finish_doc = at_finish_resp.get_json()
    at_finish_item = at_finish_doc["data"]["items"][0]
    assert at_finish_item["sample_count"] == 6
    assert at_finish_item["candidate_count"] == 6
    assert at_finish_item["excluded_count"] == 0
    at_finish_detail = client.get(
        f"/api/workbench/v1/calibration/{case.template_ref}",
        query_string={"as_of": at_finish_doc["meta"]["as_of"], "source_stamp": at_finish_doc["meta"]["source_stamp"]},
    )
    assert at_finish_detail.status_code == 200, at_finish_detail.get_json()
    assert not any(
        r["code"] == "outside_as_of" for r in at_finish_detail.get_json()["data"]["suggestion"]["exclusion_reasons"]
    )
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 2

    # 推进时钟再读：命中 10:00 入槽的基础键缓存（<= 边界热复用，0 新增查库）
    clock_now[0] = future_finish + timedelta(minutes=5)
    hit_resp = client.get("/api/workbench/v1/calibration")
    assert hit_resp.status_code == 200, hit_resp.get_json()
    hit_item = hit_resp.get_json()["data"]["items"][0]
    assert {k: v for k, v in hit_item.items() if k != "generated_at"} == {
        k: v for k, v in at_finish_item.items() if k != "generated_at"
    }
    assert hit_item["generated_at"] == clock_now[0].isoformat(timespec="seconds")
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 2

    # 公开观察最老预热项 Q0 确已被 10:00 入槽项挤出
    evicted_q0 = client.get("/api/workbench/v1/calibration", query_string={"query": filler_queries[0]})
    assert evicted_q0.status_code == 200 and evicted_q0.get_json()["data"]["items"] == []
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 3

    # 3) 回看早时刻 09:00 带原戳导出 CSV：拒绝命中 10:00 缓存，仍为 5 可用 / 6 候选 / 剔除晚于读取时间 1 条 / 截至 09:00
    csv_resp = client.get(
        "/api/workbench/v1/calibration/export",
        query_string={"format": "csv", "as_of": before_as_of, "source_stamp": before_stamp},
    )
    assert csv_resp.status_code == 200
    assert csv_resp.headers["X-Workbench-As-Of"] == before_as_of
    assert csv_resp.headers["X-Workbench-Row-Count"] == "1"
    csv_text = csv_resp.get_data(as_text=True).lstrip("\ufeff")
    csv_resp.close()
    csv_rows = list(csv.reader(io.StringIO(csv_text)))
    assert len(csv_rows) == 2
    assert csv_rows[0][9:13] == ["可用完工记录数", "待核对完工记录数", "剔除原因", "数据截至"]
    assert csv_rows[1][9:13] == ["5", "6", "完工时间晚于这次读取的时间。（1 条记录）", "2026-09-10 09:00:00"]
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 4

    # 4) 早时刻回看未驱逐晚时刻缓存：继续推进时钟仍热命中 6 条，0 新增查库
    clock_now[0] = future_finish + timedelta(minutes=10)
    late_resp = client.get("/api/workbench/v1/calibration")
    assert late_resp.status_code == 200, late_resp.get_json()
    late_item = late_resp.get_json()["data"]["items"][0]
    assert late_item["sample_count"] == 6
    assert late_item["generated_at"] == clock_now[0].isoformat(timespec="seconds")
    assert read_calls == DEFAULT_MAX_SNAPSHOT_SLOTS + 4
