"""排产运行、多目标候选、策略卡、决策对比、部分采用、偏好持久化与决策历史高杠杆业务套件。"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Tuple

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US, us_to_hours
from core.models.enums import RunCandidateStrategyRole
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    metric_difference,
    project_official_core_metrics,
)
from core.services.workbench.facts.delivery_projection import empty_delivery_summary
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.history.metric_gate import gate_history_metric
from core.services.workbench.history.projection import _extract_range_facts
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision import CORE_COVERAGE, CORE_METRIC_KEYS
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import ensure_schema
from tests.workbench.wb_catalog_support import LedgerCase, record_template_births
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_BASE as ADOPT_BASE
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import RUN_NOW, JobCase, compute, compute_two_objectives
from tests.workbench.wb_run_support import SCHEDULING_BASE as SCHED_BASE
from tests.workbench.wb_run_support import candidate_adopt_api as adopt_api
from tests.workbench.wb_run_support import candidate_adopt_service as adoption_service
from tests.workbench.wb_run_support import candidate_api as decision_api
from tests.workbench.wb_run_support import candidate_connect as connect
from tests.workbench.wb_run_support import pf as pf  # noqa: F401
from tests.workbench.wb_run_support import preflight_payload as pf_payload
from tests.workbench.wb_run_support import run_job_service as run_service
from tests.workbench.wb_trial_support import (
    HISTORY_BASE,
    adopt_candidate,
    copy_case,
    four_source_case,
    history_api,
    history_read,
    settle_part_template,
    sync_operations,
)
from tests.workbench.wb_web_api_support import make_isolated_app, withdraw_batch
from web.bootstrap.workbench_run_runtime import WorkbenchRunRuntime
from web.read_cache import get_read_cache
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.process_reads import register_process_read_routes
from web.routes.workbench.process_writes import register_process_write_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes
from web.runtime_host import install_wall_clock

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
PREF_ROOT = "/api/workbench/v1/scheduling/preferences"
_HEX48_RE = re.compile(r"[0-9a-f]{48}")


class _ControllableClock:
    def __init__(self, initial: datetime):
        self.now = initial

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, minutes: int) -> datetime:
        self.now = self.now + timedelta(minutes=minutes)
        return self.now


def _as_of_display(as_of_iso: str) -> str:
    return as_of_iso.replace("T", " ")


def _scope_sheet_map(wb) -> Dict[str, Any]:
    return {label: value for label, value in wb["比较范围"].iter_rows(values_only=True, max_col=2)}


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
        case: Any = JobCase(conn)
        case.batch("B1")
        case.operation()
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
    obj.clock = _ControllableClock(datetime(2026, 9, 9, 10, 0, 0))
    install_wall_clock(obj.app, obj.clock)
    obj.app.extensions["aps.ensure_request_db"] = lambda: g.db
    obj.app.config["DATABASE_PATH"] = str(path)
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
        steel_ref = case.ref("material", "STEEL")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=RUN_NOW.date().isoformat()),
            command=True,
            mode="single_materials",
            target_ref=bref,
            extra_refs=(steel_ref,),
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
                            "material_ref": steel_ref,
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

    full_json = full_resp.get_json()
    summary_json = summary_resp.get_json()
    full = full_json["data"]
    summary = summary_json["data"]
    summary_as_of = summary_json["meta"]["as_of"]
    assert summary["recommendation"] == full["recommendation"]
    assert summary["selection_basis"] == full["selection_basis"]
    assert len(summary["candidates"]) == len(full["candidates"]) == 2
    assert [c["candidate_ref"] for c in summary["candidates"]] == [c["candidate_ref"] for c in full["candidates"]]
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

    # 选非推荐方案作为所选方案，核对推荐说明“推荐方案值”、过程可读范围成员与 6 单分区 CSV 三列身份
    rec_ref = full["recommendation"]["candidate_ref"]
    other_ref = next(ref for ref in refs if ref != rec_ref)
    by_ref = {cand["candidate_ref"]: cand for cand in full["candidates"]}
    rec_label, other_label = by_ref[rec_ref]["label"], by_ref[other_ref]["label"]
    assert rec_label != other_label

    diverged = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision",
        query_string={"reference_candidate_ref": other_ref, "selected_candidate_ref": other_ref},
    )
    assert diverged.status_code == 200
    div_json = diverged.get_json()
    div_data = div_json["data"]
    div_as_of = div_json["meta"]["as_of"]

    case.clock.advance(minutes=10)
    all_xlsx = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": other_ref,
            "reference_candidate_ref": other_ref,
            "as_of": div_as_of,
            "section": "all",
            "format": "xlsx",
        },
    )
    assert all_xlsx.status_code == 200 and len(all_xlsx.data) > 0
    assert all_xlsx.headers["X-Workbench-As-Of"] == div_as_of
    assert int(all_xlsx.headers["X-Workbench-Row-Count"]) > 0
    wb = load_workbook(io.BytesIO(all_xlsx.data), read_only=True, data_only=True)
    try:
        assert _scope_sheet_map(wb)["读取时间"] == _as_of_display(div_as_of)
        rec_rows = list(wb["推荐说明"].iter_rows(values_only=True))
        rec_headers = list(rec_rows[0])
        assert "记录类型" in rec_headers
        assert "推荐方案值" in rec_headers
        assert "差值（推荐方案减对比基准）" in rec_headers
        assert "相关明细侧别" in rec_headers and "关联依据" in rec_headers
        for forbidden in ("record_kind", "指标标识", "所选方案值", "差值", "相关明细筛选项", "相关明细筛选值"):
            assert forbidden not in rec_headers
        rec_dicts = [dict(zip(rec_headers, row)) for row in rec_rows[1:]]
        assert rec_dicts
        assert {row["读取时间"] for row in rec_dicts} == {_as_of_display(div_as_of)}
        assert {row["推荐方案"] for row in rec_dicts} == {rec_label}
        assert {row["所选方案"] for row in rec_dicts} == {other_label}
        assert {"推荐结论", "选择依据", "指标差异", "关联依据"} <= {row["记录类型"] for row in rec_dicts}
        rec_str_cells = [cell for row in rec_rows[1:] for cell in row if isinstance(cell, str)]
        assert rec_str_cells
        for cell in rec_str_cells:
            assert not _HEX48_RE.search(cell), cell
        diff_by_name = {row["名称"]: row for row in rec_dicts if row["记录类型"] == "指标差异"}
        expected_diffs = {
            item["label"]: item for item in div_data["recommendation"]["current_comparison"]["all_differences"]
        }
        assert set(diff_by_name) == set(expected_diffs)
        checked_diffs = [
            (label, item)
            for label, item in expected_diffs.items()
            if item["unit"] != "%" and item["selected_value"] is not None
        ]
        assert checked_diffs
        for label, item in checked_diffs:
            assert diff_by_name[label]["推荐方案值"] == item["selected_value"]

        comp_headers = list(next(wb["工序安排"].iter_rows(values_only=True)))
        assert "record_kind" not in comp_headers and "安排分类" not in comp_headers
        assert "批次工序安排状态" in comp_headers
        rem_headers = list(next(wb["剩余需求"].iter_rows(values_only=True)))
        assert "record_kind" not in rem_headers and "外协组编号" not in rem_headers and "外协组" in rem_headers

        for proc_sheet in ("共同计算", "目标预算", "进步事件", "搜索阶段", "评价范围", "范围成员"):
            p_headers = list(next(wb[proc_sheet].iter_rows(values_only=True)))
            for forbidden in ("record_kind", "优化方向", "方向无赢家原因码", "成员永久编号"):
                assert forbidden not in p_headers, (proc_sheet, p_headers)
        member_rows = list(wb["范围成员"].iter_rows(values_only=True))
        assert tuple(member_rows[0])[-6:] == (
            "评价范围编号",
            "成员类型",
            "成员顺序",
            "批次号",
            "工序号",
            "工序名称",
        )
        member_str_cells = [cell for row in member_rows[1:] for cell in row if isinstance(cell, str)]
        assert len(member_rows) > 1 and member_str_cells
        for cell in member_str_cells:
            assert not _HEX48_RE.search(cell), cell
    finally:
        wb.close()

    # 6 类单分区 CSV 均前置 ("对比基准", "所选方案", "推荐方案") 三列身份；
    # batches 分区交换基准与所选（非推荐作基准、推荐作所选），其余五项保持推荐作基准、非推荐作所选，锁死基准列与推荐列不可混用。
    m1_ref = case.ref("machine", "M1")
    detail_csv_cases = [
        ("batches", f"{SCHED_BASE}/runs/{run_ref}/decision/batches", {}),
        ("operations", f"{SCHED_BASE}/runs/{run_ref}/decision/operations", {}),
        ("resources", f"{SCHED_BASE}/runs/{run_ref}/decision/resources", {"resource_kind": "machine"}),
        (
            "resource-days",
            f"{SCHED_BASE}/runs/{run_ref}/decision/resource-days",
            {"resource_kind": "machine", "resource_ref": m1_ref, "grain": "day"},
        ),
        ("preparation", f"{SCHED_BASE}/runs/{run_ref}/decision/preparation", {}),
        ("changeovers", f"{SCHED_BASE}/runs/{run_ref}/decision/changeovers", {"sort": "machine_label"}),
    ]
    parsed_by_section = {}
    for section_name, detail_url, extra in detail_csv_cases:
        if section_name == "batches":
            ref_cand, sel_cand, expected_cols = other_ref, rec_ref, [other_label, rec_label, rec_label]
        else:
            ref_cand, sel_cand, expected_cols = rec_ref, other_ref, [rec_label, other_label, rec_label]
        q = {"selected_candidate_ref": sel_cand, "reference_candidate_ref": ref_cand, **extra}
        detail_resp = client.get(detail_url, query_string=q)
        assert detail_resp.status_code == 200, (section_name, detail_resp.get_json())
        detail_json = detail_resp.get_json()
        detail_as_of = detail_json["meta"]["as_of"]
        page_total = detail_json["data"]["page"]["total"]
        case.clock.advance(minutes=1)
        csv_resp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/export",
            query_string={**q, "as_of": detail_as_of, "section": section_name, "format": "csv"},
        )
        assert csv_resp.status_code == 200, (section_name, csv_resp.data)
        assert csv_resp.headers["X-Workbench-As-Of"] == detail_as_of
        assert int(csv_resp.headers["X-Workbench-Row-Count"]) == page_total
        parsed = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
        assert parsed[0][:3] == ["对比基准", "所选方案", "推荐方案"], (section_name, parsed[0][:5])
        assert 0 < page_total == len(parsed) - 1, (section_name, page_total, len(parsed) - 1)
        for row in parsed[1:]:
            assert row[:3] == expected_cols, (section_name, row[:3])
        parsed_by_section[section_name] = parsed
    op_parsed = parsed_by_section["operations"]
    op_dicts = [dict(zip(op_parsed[0], r)) for r in op_parsed[1:]]
    assert op_dicts and any("M1 · Original lathe" in (row["所选设备"] or "") for row in op_dicts)

    # 决策范围说明（筛选设备/资源输出 编码 · 名称）
    op_filtered = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/operations",
        query_string={
            "selected_candidate_ref": other_ref,
            "reference_candidate_ref": other_ref,
            "resource_ref": m1_ref,
        },
    )
    assert op_filtered.status_code == 200
    op_filtered_as_of = op_filtered.get_json()["meta"]["as_of"]
    case.clock.advance(minutes=2)
    op_filtered_xlsx = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": other_ref,
            "reference_candidate_ref": other_ref,
            "resource_ref": m1_ref,
            "as_of": op_filtered_as_of,
            "section": "operations",
            "format": "xlsx",
        },
    )
    assert op_filtered_xlsx.status_code == 200
    assert op_filtered_xlsx.headers["X-Workbench-As-Of"] == op_filtered_as_of
    wb_scope = load_workbook(io.BytesIO(op_filtered_xlsx.data), read_only=True, data_only=True)
    try:
        scope_map = _scope_sheet_map(wb_scope)
        assert scope_map["读取时间"] == _as_of_display(op_filtered_as_of)
        assert "M1 · Original lathe" in str(scope_map["筛选条件"])
    finally:
        wb_scope.close()

    # 推荐与过程单文件 CSV 带中文记录类型且无 48 位哈希，且头与行内读取时间保持首屏 T0
    for sec, read_url in (
        ("recommendation", f"{SCHED_BASE}/runs/{run_ref}/decision/summary"),
        ("process", f"{SCHED_BASE}/runs/{run_ref}/decision/process"),
    ):
        sec_q = {"selected_candidate_ref": other_ref, "reference_candidate_ref": other_ref}
        sec_read = client.get(read_url, query_string=sec_q)
        assert sec_read.status_code == 200, (sec, sec_read.get_json())
        sec_as_of = sec_read.get_json()["meta"]["as_of"]
        case.clock.advance(minutes=3)
        sec_resp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/export",
            query_string={**sec_q, "as_of": sec_as_of, "section": sec, "format": "csv"},
        )
        assert sec_resp.status_code == 200, (sec, sec_resp.data)
        assert sec_resp.headers["X-Workbench-As-Of"] == sec_as_of
        sec_text = sec_resp.data.decode("utf-8-sig")
        assert not _HEX48_RE.search(sec_text), sec
        sec_rows = list(csv.reader(io.StringIO(sec_text)))
        assert "记录类型" in sec_rows[0] and "record_kind" not in sec_rows[0]
        sec_dicts = [dict(zip(sec_rows[0], r)) for r in sec_rows[1:]]
        assert len(sec_dicts) == int(sec_resp.headers["X-Workbench-Row-Count"]) > 0
        assert {row["读取时间"] for row in sec_dicts} == {_as_of_display(sec_as_of)}

    case.clock.advance(minutes=5)
    for fmt in ("csv", "xlsx"):
        exp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/export",
            query_string={
                "selected_candidate_ref": refs[0],
                "reference_candidate_ref": refs[-1],
                "as_of": summary_as_of,
                "section": "overview",
                "format": fmt,
            },
        )
        assert exp.status_code == 200 and len(exp.data) > 0
        assert exp.headers["X-Workbench-As-Of"] == summary_as_of
        assert int(exp.headers["X-Workbench-Row-Count"]) > 0
        if fmt == "csv":
            ov_rows = list(csv.DictReader(io.StringIO(exp.data.decode("utf-8-sig"))))
            assert len(ov_rows) == int(exp.headers["X-Workbench-Row-Count"])
            assert {rec_label, other_label} <= {row["候选名称"] for row in ov_rows}
        else:
            wb_ov = load_workbook(io.BytesIO(exp.data), read_only=True, data_only=True)
            try:
                assert _scope_sheet_map(wb_ov)["读取时间"] == _as_of_display(summary_as_of)
            finally:
                wb_ov.close()

    # B2 CLI 省略 as_of 兼容：响应头使用当前推进后的工厂时钟 T1
    b2_cli_t1 = case.clock.advance(minutes=4).isoformat(timespec="seconds")
    b2_cli_exp = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": refs[0],
            "reference_candidate_ref": refs[-1],
            "section": "overview",
            "format": "csv",
        },
    )
    assert b2_cli_exp.status_code == 200
    assert b2_cli_exp.headers["X-Workbench-As-Of"] == b2_cli_t1
    cli_ov_rows = list(csv.DictReader(io.StringIO(b2_cli_exp.data.decode("utf-8-sig"))))
    assert len(cli_ov_rows) == int(b2_cli_exp.headers["X-Workbench-Row-Count"])
    assert cli_ov_rows == ov_rows

    # B1 报完工结案退出 + B2 保留 1 条普通任务的完整范围混合候选导出：CSV 须 2 行（工序安排 B2 + 批次交付 B1），XLSX 主表 1 行、超期核对含 B1/B2
    ledger = LedgerCase(case.conn)
    ledger.plan(1, [case.op_id], start="2026-09-08T08:00:00", end="2026-09-08T10:00:00")
    ledger.command(
        "create",
        ledger.task(1, case.op_id),
        ledger.values(
            1,
            effective_processing_hours=2,
            actual_start="2026-09-08T08:00:00",
            actual_end="2026-09-08T10:00:00",
        ),
    )
    _, mixed_refs = compute(case, case.settings("B1", "B2"), key="run-request-00000002")
    mixed_cand_ref = mixed_refs[0]
    cand_ws = client.get(f"{SCHED_BASE}/candidates/{mixed_cand_ref}/workspace")
    assert cand_ws.status_code == 200, cand_ws.get_json()
    cand_ws_json = cand_ws.get_json()
    cand_as_of = cand_ws_json["meta"]["as_of"]
    cand_data = cand_ws_json["data"]
    assert cand_data["task_count"] == 1 and [t["batch_label"] for t in cand_data["tasks"]] == ["B2"]
    assert cand_data["unplanned_operation_count"] == 0
    assert [item["batch_id"] for item in cand_data["delivery_risks"]["items"]] == ["B1", "B2"]
    assert cand_data["delivery_risks"]["summary"]["closed_out_batch_count"] == 1

    case.clock.advance(minutes=10)
    cand_csv = client.get(
        f"{SCHED_BASE}/candidates/{mixed_cand_ref}/export",
        query_string={"as_of": cand_as_of, "format": "csv"},
    )
    assert cand_csv.status_code == 200
    assert cand_csv.headers["X-Workbench-As-Of"] == cand_as_of
    assert cand_csv.headers["X-Workbench-Row-Count"] == "2"
    cand_rows = list(csv.reader(io.StringIO(cand_csv.data.decode("utf-8-sig"))))
    assert len(cand_rows[0]) == 28 and len(cand_rows) == 3
    assert all(len(row) == 28 for row in cand_rows[1:])
    assert [(row[0], row[8]) for row in cand_rows[1:]] == [("工序安排", "B2"), ("批次交付", "B1")]
    cand_csv_dicts = [dict(zip(cand_rows[0], r)) for r in cand_rows[1:]]
    assert {r["读取时间"] for r in cand_csv_dicts} == {_as_of_display(cand_as_of)}

    cand_xlsx = client.get(
        f"{SCHED_BASE}/candidates/{mixed_cand_ref}/export",
        query_string={"as_of": cand_as_of, "format": "xlsx"},
    )
    assert cand_xlsx.status_code == 200
    assert cand_xlsx.headers["X-Workbench-As-Of"] == cand_as_of
    assert cand_xlsx.headers["X-Workbench-Row-Count"] == "1"
    cwb = load_workbook(io.BytesIO(cand_xlsx.data), read_only=True, data_only=True)
    try:
        main_rows = list(cwb["候选任务"].iter_rows(values_only=True))
        diag_rows = list(cwb["批次超期核对"].iter_rows(values_only=True))
    finally:
        cwb.close()
    assert [(row[0], row[8]) for row in main_rows[1:]] == [("工序安排", "B2")]
    main_dicts = [dict(zip(main_rows[0], r)) for r in main_rows[1:]]
    assert {r["读取时间"] for r in main_dicts} == {_as_of_display(cand_as_of)}
    assert [r[0] for r in diag_rows[1:]] == ["B1", "B2"]

    # B1 CLI 省略 as_of 兼容：响应头与文件内读取时间均取当前推进后的工厂时钟 T1
    b1_cli_t1 = case.clock.advance(minutes=4).isoformat(timespec="seconds")
    b1_cli_csv = client.get(
        f"{SCHED_BASE}/candidates/{mixed_cand_ref}/export",
        query_string={"format": "csv"},
    )
    assert b1_cli_csv.status_code == 200
    assert b1_cli_csv.headers["X-Workbench-As-Of"] == b1_cli_t1
    b1_cli_dicts = list(csv.DictReader(io.StringIO(b1_cli_csv.data.decode("utf-8-sig"))))
    assert len(b1_cli_dicts) == 2 and {r["读取时间"] for r in b1_cli_dicts} == {_as_of_display(b1_cli_t1)}


def test_decision_changeovers_machine_label_sort_asc_desc_and_export(run_case):
    """III-2: 换型列表与 CSV 导出按 machine_label 升/降序严格按设备名称排序（不按设备编码顺排）。"""
    case = run_case
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling')")
    conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M2', 'Alpha lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2'), ('M2', 'T1'), ('M2', 'T2')")
    conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O2', 'Alpha operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O2', 'M2')")
    conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-09' WHERE batch_id='B1'")
    conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (2 * HOUR_US, case.op_id))
    for code, kind, machine, operator, due in (
        ("B2", "T2", "M1", "O1", "2026-09-10"),
        ("B3", "T1", "M2", "O2", "2026-09-09"),
        ("B4", "T2", "M2", "O2", "2026-09-10"),
    ):
        case.batch(code, quantity=1, due_date=due)
        case.operation(
            code,
            unit_us=2 * HOUR_US,
            op_type_id=kind,
            op_type_name="Turning" if kind == "T1" else "Milling",
            machine_id=machine,
            operator_id=operator,
        )
    conn.commit()

    run_ref, refs = compute(case, case.settings("B1", "B2", "B3", "B4", search_depth_tier="fast"))
    cand_ref = refs[0]
    client = decision_api(case)

    labels_by_order: Dict[str, Any] = {}
    for order in ("asc", "desc"):
        q = {
            "selected_candidate_ref": cand_ref,
            "reference_candidate_ref": cand_ref,
            "sort": "machine_label",
            "order": order,
        }
        resp = client.get(f"{SCHED_BASE}/runs/{run_ref}/decision/changeovers", query_string=q)
        assert resp.status_code == 200, (order, resp.get_json())
        payload = resp.get_json()
        items = payload["data"]["items"]
        labels = [item["machine_label"] for item in items]
        assert set(labels) == {"Alpha lathe", "Original lathe"}, (order, labels)
        assert labels == sorted(labels, reverse=order == "desc"), (order, labels)
        labels_by_order[order] = labels

        csv_resp = client.get(
            f"{SCHED_BASE}/runs/{run_ref}/decision/export",
            query_string={**q, "as_of": payload["meta"]["as_of"], "section": "changeovers", "format": "csv"},
        )
        assert csv_resp.status_code == 200, (order, csv_resp.data)
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
        assert [row["设备名称"] for row in csv_rows] == labels, (order, csv_rows)

    assert labels_by_order["asc"] != labels_by_order["desc"]


def _seed_dual_external_group_batch(case) -> int:
    day_us = 24 * HOUR_US
    case.conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('EXT', '热处理', 'external')")
    case.conn.execute(
        "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status) VALUES ('SUP1', '协力厂', ?, 'active')",
        (2 * day_us,),
    )
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('SUP1', 'EXT')")
    case.conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-EXT', '双外协件')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) VALUES "
        "('EG1', 'P-EXT', 2, 3, 'merged', ?, 'SUP1'), "
        "('EG2', 'P-EXT', 5, 6, 'merged', ?, 'SUP1')",
        (2 * day_us, 2 * day_us),
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, ext_group_id, setup_us, unit_us) VALUES "
        "('P-EXT', 1, 'T1', 'Turning', 'internal', NULL, NULL, NULL, 0, ?), "
        "('P-EXT', 2, 'EXT', '热处理', 'external', 'SUP1', ?, 'EG1', NULL, NULL), "
        "('P-EXT', 3, 'EXT', '热处理', 'external', 'SUP1', ?, 'EG1', NULL, NULL), "
        "('P-EXT', 4, 'T1', 'Turning', 'internal', NULL, NULL, NULL, 0, ?), "
        "('P-EXT', 5, 'EXT', '热处理', 'external', 'SUP1', ?, 'EG2', NULL, NULL), "
        "('P-EXT', 6, 'EXT', '热处理', 'external', 'SUP1', ?, 'EG2', NULL, NULL)",
        (HOUR_US, day_us, day_us, HOUR_US, day_us, day_us),
    )
    case.batch("B-EXT", part_no="P-EXT", quantity=1, due_date="2026-09-25")
    case.operation("B-EXT", seq=1, unit_us=HOUR_US)
    for seq in (2, 3):
        case.operation(
            "B-EXT",
            seq=seq,
            op_type_id="EXT",
            op_type_name="热处理",
            source="external",
            machine_id=None,
            operator_id=None,
            supplier_id="SUP1",
            setup_us=None,
            unit_us=None,
            ext_us=day_us,
        )
    mid_op_id = case.operation("B-EXT", seq=4, unit_us=HOUR_US)
    for seq in (5, 6):
        case.operation(
            "B-EXT",
            seq=seq,
            op_type_id="EXT",
            op_type_name="热处理",
            source="external",
            machine_id=None,
            operator_id=None,
            supplier_id="SUP1",
            setup_us=None,
            unit_us=None,
            ext_us=day_us,
        )
    case.conn.commit()
    return mid_op_id


def _process_api(case):
    app = make_isolated_app(
        "suite-a-process", WORKBENCH_SYSTEM_JOURNAL_DIR=case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    )
    bp = Blueprint("workbench", __name__)
    register_process_read_routes(bp)
    register_process_write_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind():
        g.db = case.conn

    return app.test_client()


def test_merged_external_group_labels_stay_stable_across_unplanned_and_filtered_exports(run_case):
    """两组独立合并外协（第 2–3、5–6 序各 2 天）：短窗致第二组未排、采用后改第 4 序工时按 moved 筛选导出，
    HTTP DTO 与《工序变化》/《准备需求》/《剩余需求》跨表始终稳定为外协组 1 与外协组 2。"""
    case = run_case
    mid_op_id = _seed_dual_external_group_batch(case)
    client = decision_api(case)

    # 1) 短窗（09-09 ~ 09-11）令第 2–3 序（外协组 1）排入、第 5–6 序（外协组 2）超出窗口未排
    short_run_ref, short_refs = compute(
        case,
        case.settings("B-EXT", start_date="2026-09-09", end_date="2026-09-11"),
        key="ext-group-short-0001",
    )
    short_cand = short_refs[0]
    short_q = {"selected_candidate_ref": short_cand}

    short_ops_resp = client.get(f"{SCHED_BASE}/runs/{short_run_ref}/decision/operations", query_string=short_q)
    assert short_ops_resp.status_code == 200, short_ops_resp.get_json()
    short_ops_by_seq = {row["sequence"]: row for row in short_ops_resp.get_json()["data"]["items"]}
    for seq in (2, 3):
        assert short_ops_by_seq[seq]["runtime_effort"]["after"]["external_group_label"] == "B-EXT · 外协组 1"
    for seq in (5, 6):
        assert short_ops_by_seq[seq]["runtime_effort"]["after"]["external_group_label"] == "B-EXT · 外协组 2"

    short_prep_resp = client.get(
        f"{SCHED_BASE}/runs/{short_run_ref}/decision/preparation",
        query_string={**short_q, "work_scope": "remaining"},
    )
    assert short_prep_resp.status_code == 200, short_prep_resp.get_json()
    short_prep_json = short_prep_resp.get_json()
    short_prep_as_of = short_prep_json["meta"]["as_of"]
    short_rem_prep_seqs = [row["sequence"] for row in short_prep_json["data"]["items"]]
    assert 2 not in short_rem_prep_seqs and 3 not in short_rem_prep_seqs and 5 in short_rem_prep_seqs
    short_rem_prep_op5 = next(row for row in short_prep_json["data"]["items"] if row["sequence"] == 5)
    assert short_rem_prep_op5["after"]["external_group_label"] == "B-EXT · 外协组 2"

    case.clock.advance(minutes=5)
    short_prep_csv = client.get(
        f"{SCHED_BASE}/runs/{short_run_ref}/decision/export",
        query_string={
            **short_q,
            "work_scope": "remaining",
            "as_of": short_prep_as_of,
            "section": "preparation",
            "format": "csv",
        },
    )
    assert short_prep_csv.status_code == 200, short_prep_csv.data
    assert short_prep_csv.headers["X-Workbench-As-Of"] == short_prep_as_of
    short_prep_rows = list(csv.DictReader(io.StringIO(short_prep_csv.data.decode("utf-8-sig"))))
    assert len(short_prep_rows) == int(short_prep_csv.headers["X-Workbench-Row-Count"])
    assert [int(r["工序号"]) for r in short_prep_rows] == short_rem_prep_seqs
    assert next(r for r in short_prep_rows if int(r["工序号"]) == 5)["所选外协组"] == "B-EXT · 外协组 2"

    short_sum_as_of = client.get(
        f"{SCHED_BASE}/runs/{short_run_ref}/decision/summary", query_string=short_q
    ).get_json()["meta"]["as_of"]
    case.clock.advance(minutes=5)
    short_all_xlsx = client.get(
        f"{SCHED_BASE}/runs/{short_run_ref}/decision/export",
        query_string={**short_q, "as_of": short_sum_as_of, "section": "all", "format": "xlsx"},
    )
    assert short_all_xlsx.status_code == 200, short_all_xlsx.data
    assert short_all_xlsx.headers["X-Workbench-As-Of"] == short_sum_as_of
    wb_short = load_workbook(io.BytesIO(short_all_xlsx.data), read_only=True, data_only=True)
    try:
        assert _scope_sheet_map(wb_short)["读取时间"] == _as_of_display(short_sum_as_of)
        ops_sheet = list(wb_short["工序变化"].iter_rows(values_only=True))
        ops_dicts = [dict(zip(ops_sheet[0], r)) for r in ops_sheet[1:]]
        assert next(r for r in ops_dicts if r["工序号"] == 2)["所选所需工时：外协组"] == "B-EXT · 外协组 1"
        assert next(r for r in ops_dicts if r["工序号"] == 5)["所选所需工时：外协组"] == "B-EXT · 外协组 2"

        prep_sheet = list(wb_short["准备需求"].iter_rows(values_only=True))
        prep_dicts = [dict(zip(prep_sheet[0], r)) for r in prep_sheet[1:]]
        assert next(r for r in prep_dicts if r["工序号"] == 2)["所选外协组"] == "B-EXT · 外协组 1"
        assert next(r for r in prep_dicts if r["工序号"] == 5)["所选外协组"] == "B-EXT · 外协组 2"

        rem_sheet = list(wb_short["剩余需求"].iter_rows(values_only=True))
        rem_dicts = [dict(zip(rem_sheet[0], r)) for r in rem_sheet[1:]]
        rem_op5_rows = [r for r in rem_dicts if r["批次号"] == "B-EXT" and r["工序号"] == 5]
        assert rem_op5_rows
        assert {r["外协组"] for r in rem_op5_rows} == {"B-EXT · 外协组 2"}
    finally:
        wb_short.close()

    # 2) 长窗排产并采用为正式计划 V1 → 改第 4 序工时重排 V2 → 按 change_kind=moved 筛选导出（第 2–3 序被过滤）
    _, v1_refs = compute(
        case,
        case.settings("B-EXT", start_date="2026-09-09", end_date="2026-09-20"),
        key="ext-group-v1-0001",
    )
    adopter = adoption_service(case.conn)
    v1_prev = adopter.preview(v1_refs[0])
    assert v1_prev["validation"]["can_adopt"] is True, v1_prev
    adopter.adopt(v1_refs[0], "ext-group-v1-adopt-01", INTENT)

    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (3 * HOUR_US, mid_op_id))
    case.conn.commit()
    v2_run_ref, v2_refs = compute(
        case,
        case.settings("B-EXT", start_date="2026-09-09", end_date="2026-09-20"),
        key="ext-group-v2-0001",
    )
    v2_cand = v2_refs[0]
    v2_q = {"selected_candidate_ref": v2_cand}

    moved_ops_resp = client.get(
        f"{SCHED_BASE}/runs/{v2_run_ref}/decision/operations",
        query_string={**v2_q, "change_kind": "moved"},
    )
    assert moved_ops_resp.status_code == 200, moved_ops_resp.get_json()
    moved_ops_json = moved_ops_resp.get_json()
    moved_ops_as_of = moved_ops_json["meta"]["as_of"]
    moved_seqs = [row["sequence"] for row in moved_ops_json["data"]["items"]]
    assert 2 not in moved_seqs and 3 not in moved_seqs and 5 in moved_seqs
    moved_op5 = next(row for row in moved_ops_json["data"]["items"] if row["sequence"] == 5)
    assert moved_op5["runtime_effort"]["before"]["external_group_label"] == "B-EXT · 外协组 2"
    assert moved_op5["runtime_effort"]["after"]["external_group_label"] == "B-EXT · 外协组 2"

    case.clock.advance(minutes=5)
    moved_ops_csv = client.get(
        f"{SCHED_BASE}/runs/{v2_run_ref}/decision/export",
        query_string={
            **v2_q,
            "change_kind": "moved",
            "as_of": moved_ops_as_of,
            "section": "operations",
            "format": "csv",
        },
    )
    assert moved_ops_csv.status_code == 200, moved_ops_csv.data
    assert moved_ops_csv.headers["X-Workbench-As-Of"] == moved_ops_as_of
    moved_csv_rows = list(csv.DictReader(io.StringIO(moved_ops_csv.data.decode("utf-8-sig"))))
    assert len(moved_csv_rows) == int(moved_ops_csv.headers["X-Workbench-Row-Count"])
    assert [int(r["工序号"]) for r in moved_csv_rows] == moved_seqs
    moved_csv_op5 = next(r for r in moved_csv_rows if int(r["工序号"]) == 5)
    assert moved_csv_op5["对比基准所需工时：外协组"] == "B-EXT · 外协组 2"
    assert moved_csv_op5["所选所需工时：外协组"] == "B-EXT · 外协组 2"

    v2_prep_resp = client.get(f"{SCHED_BASE}/runs/{v2_run_ref}/decision/preparation", query_string=v2_q)
    assert v2_prep_resp.status_code == 200, v2_prep_resp.get_json()
    v2_prep_json = v2_prep_resp.get_json()
    v2_prep_as_of = v2_prep_json["meta"]["as_of"]
    v2_prep_by_seq = {row["sequence"]: row for row in v2_prep_json["data"]["items"]}
    assert v2_prep_by_seq[2]["before"]["external_group_label"] == "B-EXT · 外协组 1"
    assert v2_prep_by_seq[2]["after"]["external_group_label"] == "B-EXT · 外协组 1"
    assert v2_prep_by_seq[5]["before"]["external_group_label"] == "B-EXT · 外协组 2"
    assert v2_prep_by_seq[5]["after"]["external_group_label"] == "B-EXT · 外协组 2"

    case.clock.advance(minutes=5)
    v2_prep_csv = client.get(
        f"{SCHED_BASE}/runs/{v2_run_ref}/decision/export",
        query_string={
            **v2_q,
            "as_of": v2_prep_as_of,
            "section": "preparation",
            "format": "csv",
        },
    )
    assert v2_prep_csv.status_code == 200, v2_prep_csv.data
    assert v2_prep_csv.headers["X-Workbench-As-Of"] == v2_prep_as_of
    v2_prep_rows = list(csv.DictReader(io.StringIO(v2_prep_csv.data.decode("utf-8-sig"))))
    assert len(v2_prep_rows) == int(v2_prep_csv.headers["X-Workbench-Row-Count"])
    v2_prep_csv_by_seq = {int(r["工序号"]): r for r in v2_prep_rows}
    assert v2_prep_csv_by_seq[2]["对比基准外协组"] == "B-EXT · 外协组 1"
    assert v2_prep_csv_by_seq[2]["所选外协组"] == "B-EXT · 外协组 1"
    assert v2_prep_csv_by_seq[5]["对比基准外协组"] == "B-EXT · 外协组 2"
    assert v2_prep_csv_by_seq[5]["所选外协组"] == "B-EXT · 外协组 2"


def test_merged_external_group_labels_survive_official_member_replacement_across_all_views(run_case):
    """长窗采用 V1 → 撤出 B-EXT → 经真实工艺仅解除第 2–3 序 EG1 合并外协 → sync_operations → 短窗重排（第 5–6 序未排）：
    第 2–3 序永久工序被替换而第 5–6 序保持原永久工序与组引用；两比较模式下全部 6 类入口均稳定显示「B-EXT · 外协组 2」。"""
    case = run_case
    _seed_dual_external_group_batch(case)
    settle_part_template(case.conn, "P-EXT")
    record_template_births(case.conn, "B-EXT")
    client = decision_api(case)

    # 1) 长窗排产并采用为正式计划 V1，记录第 2、5 序原始永久工序引用与第 5 序永久组引用
    v1_run_ref, v1_refs = compute(
        case,
        case.settings("B-EXT", start_date="2026-09-09", end_date="2026-09-20"),
        key="ext-replace-v1-0001",
    )
    v1_ops_resp = client.get(
        f"{SCHED_BASE}/runs/{v1_run_ref}/decision/operations",
        query_string={"selected_candidate_ref": v1_refs[0]},
    )
    assert v1_ops_resp.status_code == 200, v1_ops_resp.get_json()
    v1_ops_by_seq = {row["sequence"]: row for row in v1_ops_resp.get_json()["data"]["items"]}
    old_op2_ref = v1_ops_by_seq[2]["operation_ref"]
    old_op5_ref = v1_ops_by_seq[5]["operation_ref"]
    old_op5_group_id = v1_ops_by_seq[5]["runtime_effort"]["after"]["external_group_id"]
    assert v1_ops_by_seq[2]["runtime_effort"]["after"]["external_group_id"] is not None
    assert old_op5_group_id is not None

    adopter = adoption_service(case.conn)
    v1_prev = adopter.preview(v1_refs[0])
    assert v1_prev["validation"]["can_adopt"] is True, v1_prev
    adopter.adopt(v1_refs[0], "ext-replace-v1-adopt-01", INTENT)

    # 2) 撤出 B-EXT → 经真实工艺 stage-preview + groups_confirm 仅解除第 2–3 序 EG1 → sync_operations
    withdraw_batch(case.conn, "B-EXT")
    proc_client = _process_api(case)
    part_ref = case.ref("part", "P-EXT")
    detail_resp = proc_client.get(f"/api/workbench/v1/entities/part/{part_ref}")
    assert detail_resp.status_code == 200, detail_resp.get_json()
    detail_json = detail_resp.get_json()
    active_ops_by_seq = {op["sequence"]: op for op in detail_json["data"]["operations"] if op["status"] == "active"}
    ext_groups = detail_json["data"]["external_groups"]
    eg1 = next(g for g in ext_groups if g["start_sequence"] == 2 and g["end_sequence"] == 3)
    eg2 = next(g for g in ext_groups if g["start_sequence"] == 5 and g["end_sequence"] == 6)
    grp_payload = {
        "groups": [
            {
                "ref": eg2["ref"],
                "operation_refs": [active_ops_by_seq[5]["ref"], active_ops_by_seq[6]["ref"]],
                "supplier_ref": active_ops_by_seq[5]["supplier_ref"],
                "total_days": eg2["total_days"],
            }
        ],
        "discard_group_refs": [eg1["ref"]],
    }
    gprev = proc_client.post(
        f"/api/workbench/v1/process/{part_ref}/stage-preview",
        json={"action": "groups_confirm", "input": grp_payload, "source_stamp": detail_json["meta"]["source_stamp"]},
    )
    assert gprev.status_code == 200, gprev.get_json()
    gconf = proc_client.post(
        f"/api/workbench/v1/process/{part_ref}/groups_confirm",
        json={
            "request_key": "ext-replace-groups-confirm-01",
            "input": {"preview_ref": gprev.get_json()["data"]["preview_ref"]},
        },
    )
    assert gconf.status_code == 200, gconf.get_json()

    sync_operations(case, "B-EXT", "ext-replace-sync-01")

    # 3) 短窗（09-09 ~ 09-11）重排，第 5–6 序未排入
    v2_run_ref, v2_refs = compute(
        case,
        case.settings("B-EXT", start_date="2026-09-09", end_date="2026-09-11"),
        key="ext-replace-v2-short-0001",
    )
    v2_cand = v2_refs[0]
    official_q = {"comparison_mode": "admission_official", "selected_candidate_ref": v2_cand}
    candidate_q = {
        "comparison_mode": "candidates",
        "reference_candidate_ref": v2_cand,
        "selected_candidate_ref": v2_cand,
    }

    # 先验证第 2 序永久工序已替换（无外协组），第 5 序永久工序与永久组引用均未变
    first_ops_resp = client.get(f"{SCHED_BASE}/runs/{v2_run_ref}/decision/operations", query_string=official_q)
    assert first_ops_resp.status_code == 200, first_ops_resp.get_json()
    first_ops_by_seq = {row["sequence"]: row for row in first_ops_resp.get_json()["data"]["items"]}
    assert first_ops_by_seq[2]["operation_ref"] != old_op2_ref
    assert first_ops_by_seq[2]["runtime_effort"]["after"]["external_group_id"] is None
    assert first_ops_by_seq[2]["runtime_effort"]["after"]["external_group_label"] is None
    assert first_ops_by_seq[5]["operation_ref"] == old_op5_ref
    assert first_ops_by_seq[5]["runtime_effort"]["before"]["external_group_id"] == old_op5_group_id
    assert first_ops_by_seq[5]["runtime_effort"]["after"]["external_group_id"] == old_op5_group_id

    # 4) 跨正式比较与候选自比核对：/decision/operations、/decision/preparation?work_scope=remaining、
    #    单分区 XLSX（operations / preparation）与整本 section=all XLSX（工序变化 / 准备需求 / 剩余需求）
    for mode_name, mode_q in (("admission_official", official_q), ("candidates", candidate_q)):
        ops_resp = client.get(f"{SCHED_BASE}/runs/{v2_run_ref}/decision/operations", query_string=mode_q)
        assert ops_resp.status_code == 200, (mode_name, ops_resp.get_json())
        ops_json = ops_resp.get_json()
        ops_by_seq = {row["sequence"]: row for row in ops_json["data"]["items"]}
        assert ops_by_seq[5]["runtime_effort"]["before"]["external_group_label"] == "B-EXT · 外协组 2", mode_name
        assert ops_by_seq[5]["runtime_effort"]["after"]["external_group_label"] == "B-EXT · 外协组 2", mode_name
        after_reason_msg = ops_by_seq[5]["after_state"]["reason"]["message"]
        assert "合并外协工序 B-EXT-5" in after_reason_msg, (mode_name, after_reason_msg)
        assert not _HEX48_RE.search(after_reason_msg), (mode_name, after_reason_msg)
        if mode_name == "candidates":
            before_reason_msg = ops_by_seq[5]["before_state"]["reason"]["message"]
            assert "合并外协工序 B-EXT-5" in before_reason_msg, (mode_name, before_reason_msg)
            assert not _HEX48_RE.search(before_reason_msg), (mode_name, before_reason_msg)

        prep_resp = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/preparation",
            query_string={**mode_q, "work_scope": "remaining"},
        )
        assert prep_resp.status_code == 200, (mode_name, prep_resp.get_json())
        prep_json = prep_resp.get_json()
        rem_items = prep_json["data"]["items"]
        assert 5 in [row["sequence"] for row in rem_items], (mode_name, rem_items)
        rem_op5 = next(row for row in rem_items if row["sequence"] == 5)
        assert rem_op5["before"]["external_group_label"] == "B-EXT · 外协组 2", mode_name
        assert rem_op5["after"]["external_group_label"] == "B-EXT · 外协组 2", mode_name

        # 单分区 XLSX：section=operations
        ops_as_of = ops_json["meta"]["as_of"]
        case.clock.advance(minutes=3)
        ops_xlsx = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/export",
            query_string={
                **mode_q,
                "as_of": ops_as_of,
                "section": "operations",
                "format": "xlsx",
            },
        )
        assert ops_xlsx.status_code == 200, (mode_name, ops_xlsx.data)
        assert ops_xlsx.headers["X-Workbench-As-Of"] == ops_as_of
        wb_ops = load_workbook(io.BytesIO(ops_xlsx.data), read_only=True, data_only=True)
        try:
            assert _scope_sheet_map(wb_ops)["读取时间"] == _as_of_display(ops_as_of)
            ops_sheet = list(wb_ops["工序变化"].iter_rows(values_only=True))
            ops_rows = [dict(zip(ops_sheet[0], r)) for r in ops_sheet[1:]]
            op5_row = next(r for r in ops_rows if r["工序号"] == 5)
            assert op5_row["对比基准所需工时：外协组"] == "B-EXT · 外协组 2", mode_name
            assert op5_row["所选所需工时：外协组"] == "B-EXT · 外协组 2", mode_name
            assert "合并外协工序 B-EXT-5" in str(op5_row["所选未排说明"]), (mode_name, op5_row["所选未排说明"])
            assert not _HEX48_RE.search(str(op5_row["所选未排说明"])), (mode_name, op5_row["所选未排说明"])
            if mode_name == "candidates":
                assert "合并外协工序 B-EXT-5" in str(op5_row["对比基准未排说明"]), (
                    mode_name,
                    op5_row["对比基准未排说明"],
                )
                assert not _HEX48_RE.search(str(op5_row["对比基准未排说明"])), (
                    mode_name,
                    op5_row["对比基准未排说明"],
                )
        finally:
            wb_ops.close()

        # 单分区 XLSX：section=preparation（沿用 remaining 首屏时间）
        prep_as_of = prep_json["meta"]["as_of"]
        case.clock.advance(minutes=3)
        prep_xlsx = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/export",
            query_string={
                **mode_q,
                "work_scope": "remaining",
                "as_of": prep_as_of,
                "section": "preparation",
                "format": "xlsx",
            },
        )
        assert prep_xlsx.status_code == 200, (mode_name, prep_xlsx.data)
        assert prep_xlsx.headers["X-Workbench-As-Of"] == prep_as_of
        wb_prep = load_workbook(io.BytesIO(prep_xlsx.data), read_only=True, data_only=True)
        try:
            assert _scope_sheet_map(wb_prep)["读取时间"] == _as_of_display(prep_as_of)
            prep_sheet = list(wb_prep["准备需求"].iter_rows(values_only=True))
            prep_rows = [dict(zip(prep_sheet[0], r)) for r in prep_sheet[1:]]
            prep_op5_row = next(r for r in prep_rows if r["工序号"] == 5)
            assert prep_op5_row["对比基准外协组"] == "B-EXT · 外协组 2", mode_name
            assert prep_op5_row["所选外协组"] == "B-EXT · 外协组 2", mode_name
        finally:
            wb_prep.close()

        # 整本 section=all XLSX：《工序变化》《准备需求》《剩余需求》
        mode_sum_as_of = client.get(f"{SCHED_BASE}/runs/{v2_run_ref}/decision/summary", query_string=mode_q).get_json()[
            "meta"
        ]["as_of"]
        case.clock.advance(minutes=3)
        all_xlsx = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/export",
            query_string={**mode_q, "as_of": mode_sum_as_of, "section": "all", "format": "xlsx"},
        )
        assert all_xlsx.status_code == 200, (mode_name, all_xlsx.data)
        assert all_xlsx.headers["X-Workbench-As-Of"] == mode_sum_as_of
        wb_all = load_workbook(io.BytesIO(all_xlsx.data), read_only=True, data_only=True)
        try:
            assert _scope_sheet_map(wb_all)["读取时间"] == _as_of_display(mode_sum_as_of)
            all_ops_sheet = list(wb_all["工序变化"].iter_rows(values_only=True))
            all_ops_rows = [dict(zip(all_ops_sheet[0], r)) for r in all_ops_sheet[1:]]
            all_op5 = next(r for r in all_ops_rows if r["工序号"] == 5)
            assert all_op5["对比基准所需工时：外协组"] == "B-EXT · 外协组 2", mode_name
            assert all_op5["所选所需工时：外协组"] == "B-EXT · 外协组 2", mode_name
            assert "合并外协工序 B-EXT-5" in str(all_op5["所选未排说明"]), (mode_name, all_op5["所选未排说明"])
            assert not _HEX48_RE.search(str(all_op5["所选未排说明"])), (mode_name, all_op5["所选未排说明"])
            if mode_name == "candidates":
                assert "合并外协工序 B-EXT-5" in str(all_op5["对比基准未排说明"]), (
                    mode_name,
                    all_op5["对比基准未排说明"],
                )
                assert not _HEX48_RE.search(str(all_op5["对比基准未排说明"])), (
                    mode_name,
                    all_op5["对比基准未排说明"],
                )

            all_prep_sheet = list(wb_all["准备需求"].iter_rows(values_only=True))
            all_prep_rows = [dict(zip(all_prep_sheet[0], r)) for r in all_prep_sheet[1:]]
            all_prep_op5 = next(r for r in all_prep_rows if r["工序号"] == 5)
            assert all_prep_op5["对比基准外协组"] == "B-EXT · 外协组 2", mode_name
            assert all_prep_op5["所选外协组"] == "B-EXT · 外协组 2", mode_name

            all_rem_sheet = list(wb_all["剩余需求"].iter_rows(values_only=True))
            all_rem_rows = [dict(zip(all_rem_sheet[0], r)) for r in all_rem_sheet[1:]]
            rem_op5_rows = [r for r in all_rem_rows if r["批次号"] == "B-EXT" and r["工序号"] == 5]
            assert rem_op5_rows, mode_name
            assert {r["外协组"] for r in rem_op5_rows} == {"B-EXT · 外协组 2"}, mode_name
        finally:
            wb_all.close()

    # 5) 候选工作区未排工序（冷读与热缓存二次读取均保持 B-EXT · 外协组 2）
    for attempt in range(2):
        cand_ws_resp = client.get(f"{SCHED_BASE}/candidates/{v2_cand}/workspace")
        assert cand_ws_resp.status_code == 200, (attempt, cand_ws_resp.get_json())
        unplanned_by_seq = {row["sequence"]: row for row in cand_ws_resp.get_json()["data"]["unplanned_operations"]}
        assert 5 in unplanned_by_seq, (attempt, unplanned_by_seq)
        assert unplanned_by_seq[5]["operation_ref"] == old_op5_ref
        assert unplanned_by_seq[5]["operation_effort"]["external_group_id"] == old_op5_group_id
        assert unplanned_by_seq[5]["operation_effort"]["external_group_label"] == "B-EXT · 外协组 2"
        ws_reason_msg = unplanned_by_seq[5]["reason"]["message"]
        assert "合并外协工序 B-EXT-5" in ws_reason_msg, (attempt, ws_reason_msg)
        assert not _HEX48_RE.search(ws_reason_msg), (attempt, ws_reason_msg)

    # 6) 正式参考工作区：默认视图（冷读与热缓存两次）第 5 序恒为外协组 2；full_candidate 视图含被替换的旧第 2 序（外协组 1）与第 5 序（外协组 2）
    for attempt in range(2):
        ref_ws_resp = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/reference-workspace",
            query_string=official_q,
        )
        assert ref_ws_resp.status_code == 200, (attempt, ref_ws_resp.get_json())
        ref_tasks_by_seq = {row["sequence"]: row for row in ref_ws_resp.get_json()["data"]["tasks"]}
        assert 5 in ref_tasks_by_seq, (attempt, ref_tasks_by_seq)
        assert ref_tasks_by_seq[5]["operation_ref"] == old_op5_ref
        assert ref_tasks_by_seq[5]["operation_effort"]["external_group_id"] == old_op5_group_id
        assert ref_tasks_by_seq[5]["operation_effort"]["external_group_label"] == "B-EXT · 外协组 2"

    for attempt in range(2):
        ref_full_resp = client.get(
            f"{SCHED_BASE}/runs/{v2_run_ref}/decision/reference-workspace",
            query_string={**official_q, "resource_view": "full_candidate"},
        )
        assert ref_full_resp.status_code == 200, (attempt, ref_full_resp.get_json())
        ref_full_by_seq = {row["sequence"]: row for row in ref_full_resp.get_json()["data"]["tasks"]}
        assert ref_full_by_seq[2]["operation_ref"] == old_op2_ref
        assert ref_full_by_seq[2]["operation_effort"]["external_group_label"] == "B-EXT · 外协组 1"
        assert ref_full_by_seq[5]["operation_ref"] == old_op5_ref
        assert ref_full_by_seq[5]["operation_effort"]["external_group_id"] == old_op5_group_id
        assert ref_full_by_seq[5]["operation_effort"]["external_group_label"] == "B-EXT · 外协组 2"


def test_partial_run_stage_deferral_adopts_and_unmasked_skip_blocks(run_case):
    case = run_case
    op2 = case.operation("B1", seq=2)
    _require_missing_material(case, "B1", op2)

    # 1. 仅按阶段待料 -> state == partial 且可采用
    bundle1 = case.prepare_bundle(key="suite-partial-run-0001", settings=case.settings("B1", material_strategy="stage"))
    result = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute_bundle(
        bundle1
    )
    assert result.state == "partial"
    cand_ref = result.public_head["candidates"][0]["candidate_ref"]
    client = adopt_api(case)
    preview = client.post(ADOPT_BASE + cand_ref + "/adopt-preview", json={})
    assert preview.status_code == 200
    preview_data = preview.get_json()["data"]
    assert preview_data["validation"]["can_adopt"] is True
    assert preview_data["task_count"] == 1

    adopted = client.post(
        ADOPT_BASE + cand_ref + "/adopt",
        json={
            "request_key": "suite-partial-adopt-01",
            "input": {"preview_ref": preview_data["preview_ref"], **INTENT},
        },
    )
    assert adopted.status_code == 200, adopted.get_json()
    assert [row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=1")] == [case.op_id]

    # 2. 另加缺资源跳过批次 B2 与正常同机批次 B4 -> 待料不掩盖 B2 跳过，采用预检以 candidate_incomplete 拒绝
    case.batch("B2")
    case.operation("B2", machine_id=None)
    case.batch("B4")
    case.operation("B4")
    case.conn.commit()
    bundle2 = case.prepare_bundle(
        key="suite-partial-run-0002",
        settings=case.settings("B1", "B2", "B4", material_strategy="stage", missing_resource_policy="exclude"),
    )
    res2 = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute_bundle(bundle2)
    cand2_ref = res2.public_head["candidates"][0]["candidate_ref"]
    denied = adoption_service(case.conn).preview(cand2_ref)
    assert denied["validation"]["can_adopt"] is False
    assert [item["code"] for item in denied["validation"]["issues"]] == ["candidate_incomplete"]

    # A5: 候选对比基线按开始/结束时间降序时，非空时间严格降序且未安排工序（空值）必须沉底（NULLS LAST）
    baseline_client = decision_api(SimpleNamespace(app=make_isolated_app("suite-a-baseline"), path=case.path))
    for sort_field in ("start", "end"):
        desc_resp = baseline_client.get(
            f"{SCHED_BASE}/candidates/{cand2_ref}/baseline",
            query_string={"sort": sort_field, "order": "desc"},
        )
        assert desc_resp.status_code == 200, desc_resp.get_json()
        rows = desc_resp.get_json()["data"]["comparisons"]
        times = [(r["candidate"] or r["baseline_segment"] or {}).get(sort_field) for r in rows]
        non_null = [t for t in times if t is not None]
        assert len(non_null) == 2 and non_null[0] > non_null[1], times
        assert times == non_null + [None] * (len(times) - len(non_null)) and len(times) > len(non_null), times

    # 3. 整批齐套越窗（ready_date > end_date）同时存在工序缺料 -> 两种原因并存，stage 豁免不得掩盖 ready_after_window
    case.batch("B3", ready_date="2026-09-20")
    b3_op1 = case.operation("B3", seq=1)
    _require_missing_material(case, "B3", b3_op1)
    case.conn.commit()
    bundle3 = case.prepare_bundle(
        key="suite-partial-run-0003",
        settings=case.settings("B1", "B3", start_date="2026-09-09", end_date="2026-09-12", material_strategy="stage"),
    )
    res3 = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute_bundle(bundle3)
    row_json = case.conn.execute(
        "SELECT dispositions_json FROM WorkbenchRunJobs WHERE run_ref=?", (res3.run_ref,)
    ).fetchone()[0]
    b3_disp = next(row for row in json.loads(row_json) if row["op_id"] == b3_op1)
    assert b3_disp["status"] == "skipped"
    assert {"material_not_ready", "ready_after_window"} <= {item["code"] for item in b3_disp["issues"]}
    denied3 = adoption_service(case.conn).preview(res3.public_head["candidates"][0]["candidate_ref"])
    assert denied3["validation"]["can_adopt"] is False
    assert [item["code"] for item in denied3["validation"]["issues"]] == ["candidate_incomplete"]


def test_strategy_cards_after_official_v1_expose_valid_roles_and_winners(run_case):
    case = run_case
    run_now = datetime(2026, 9, 9, 7, 30, 0)
    # 先发布 V1（含 B1）
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09"), key="suite-sc-v1-run-0001")
    adopter = adoption_service(case.conn, clock=lambda: run_now)
    v1_prev = adopter.preview(v1_refs[0])
    assert v1_prev["validation"]["can_adopt"] is True
    adopter.adopt(v1_refs[0], "suite-sc-v1-adopt-01", INTENT)

    # 新增急单 B2，基于已有正式版重排产生策略卡
    case.batch("B2", due_date="2026-09-09", priority="urgent")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2", start_date="2026-09-09"),
        material_day=run_now.date().isoformat(),
        evaluated_at=run_now,
    )
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)
    rsvc = run_service(case.conn, clock=lambda: run_now)
    rprev = rsvc.preview(admit_preflight_input_token(input_ref), now=run_now)
    assert rprev["capabilities"].get("scheduling.run") is True
    bundle = rsvc.prepare_bundle(input_ref, run_ref="a" * 48, request_key="suite-sc-v2-run-0001")
    comp = WorkbenchRunWorker(str(case.path), clock=lambda: run_now, solve_host=SHARED_SOLVE_HOST).execute_bundle(
        bundle
    )
    assert comp.state == "complete" and comp.public_head["candidates"]

    client = decision_api(case)
    summary = client.get(f"{SCHED_BASE}/runs/{comp.run_ref}/decision/summary").get_json()["data"]
    strategy_roles = [cand["strategy_role"] for cand in summary["candidates"]]
    expected_roles = {role.value for role in RunCandidateStrategyRole}
    assert len(strategy_roles) == len(expected_roles)
    assert set(strategy_roles) == expected_roles
    basis = summary["selection_basis"]
    assert basis["selected_candidate_ref"] in {cand["candidate_ref"] for cand in summary["candidates"]}
    assert set(basis["objective_winners"]) == set(basis["target_objectives"])

    # 值班台候选对比 tradeoffs 契约：resources[].business_code、supporting_refs[].label、删 machine_changes.operation_refs
    cmp_data = read_candidate_comparison(
        case.conn,
        RunCandidateReadScope(basis["selected_candidate_ref"]),
    )
    assert cmp_data["resources"]
    codes_by_kind = {(row["kind"], row["business_code"]) for row in cmp_data["resources"]}
    assert ("machine", "M1") in codes_by_kind and ("operator", "O1") in codes_by_kind
    assert "operation_refs" not in cmp_data["machine_changes"]
    all_supports = [support for diff in cmp_data["tradeoffs"]["all_differences"] for support in diff["supporting_refs"]]
    assert all_supports
    for support in all_supports:
        assert isinstance(support["label"], str) and support["label"].strip()
        assert not _HEX48_RE.search(support["label"]), support

    # A1 + A2: 夜间零可排窗必须保持公开状态 available（不能退化为原始 complete），单批筛选仅覆盖目标批次
    night_cmp = read_candidate_comparison(
        case.conn,
        RunCandidateReadScope(
            basis["selected_candidate_ref"],
            range_start="2026-09-09T20:00:00",
            range_end="2026-09-09T22:00:00",
        ),
    )
    assert night_cmp["resources"]
    for res_row in night_cmp["resources"]:
        assert res_row["before"]["state"] == "available" and res_row["before"]["peak_utilization"] is None, res_row
        assert res_row["after"]["state"] == "available" and res_row["after"]["peak_utilization"] is None, res_row

    b2_ref = case.ref("batch", "B2")
    single_cmp = read_candidate_comparison(
        case.conn,
        RunCandidateReadScope(basis["selected_candidate_ref"], batch_ref=b2_ref),
    )
    assert single_cmp["batch_refs"] == [b2_ref]
    by_code = {(row["kind"], row["business_code"]): row for row in single_cmp["resources"]}
    for pair in (("machine", "M1"), ("operator", "O1")):
        assert by_code[pair]["before"]["peak_utilization"] == 0, by_code[pair]
        assert by_code[pair]["after"]["peak_utilization"] == pytest.approx(0.375), by_code[pair]

    # A4 (CC01): 候选互比（含基准即推荐自身自比）统一按 common_refs 求交；正式基准行比较列留空 ""
    rec_ref = basis["selected_candidate_ref"]
    cand_self_q = {
        "comparison_mode": "candidates",
        "reference_candidate_ref": rec_ref,
        "selected_candidate_ref": rec_ref,
    }
    cand_self_as_of = client.get(
        f"{SCHED_BASE}/runs/{comp.run_ref}/decision/summary", query_string=cand_self_q
    ).get_json()["meta"]["as_of"]
    case.clock.advance(minutes=5)
    cand_rec_xlsx = client.get(
        f"{SCHED_BASE}/runs/{comp.run_ref}/decision/export",
        query_string={**cand_self_q, "as_of": cand_self_as_of, "section": "recommendation", "format": "xlsx"},
    )
    assert cand_rec_xlsx.status_code == 200, cand_rec_xlsx.data
    assert cand_rec_xlsx.headers["X-Workbench-As-Of"] == cand_self_as_of
    wb_cand = load_workbook(io.BytesIO(cand_rec_xlsx.data), read_only=True, data_only=True)
    try:
        comp_sheet = list(wb_cand["工序安排"].iter_rows(values_only=True))
        comp_rows = [dict(zip(comp_sheet[0], r)) for r in comp_sheet[1:]]
        rec_label = next(c["label"] for c in summary["candidates"] if c["candidate_ref"] == rec_ref)
        ref_cand_rows = [r for r in comp_rows if r["候选名称"] == rec_label]
        other_cand_rows = [r for r in comp_rows if r["候选名称"] != rec_label]
        assert ref_cand_rows and all(r["双方工序都已排齐"] == "是" for r in ref_cand_rows), ref_cand_rows
        assert other_cand_rows and all(r["双方工序都已排齐"] == "是" for r in other_cand_rows), other_cand_rows
        scope_map = _scope_sheet_map(wb_cand)
        assert scope_map["读取时间"] == _as_of_display(cand_self_as_of)
        assert (
            scope_map["推荐方案比较范围"]
            == "各候选与当前对比基准比较（含自比；正式对比基准行比较列留空）；交期差值只比较双方工序都已排齐的批次"
        )
    finally:
        wb_cand.close()

    _require_missing_material(case, "B1", case.op_id)
    bundle_miss = case.prepare_bundle(
        key="suite-sc-v3-miss-0001",
        settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"),
    )
    comp_miss = WorkbenchRunWorker(str(case.path), clock=lambda: run_now, solve_host=SHARED_SOLVE_HOST).execute_bundle(
        bundle_miss
    )
    assert comp_miss.public_head["candidates"]
    off_q = {
        "comparison_mode": "admission_official",
        "selected_candidate_ref": comp_miss.public_head["candidates"][0]["candidate_ref"],
    }
    off_dec = client.get(f"{SCHED_BASE}/runs/{comp_miss.run_ref}/decision", query_string=off_q).get_json()
    # CC02: 准备工时差值命中真实净工时贡献工序并可回查准备明细（经由 seal() 后 0 查库）
    off_diffs = {
        row["metric_key"]: row for row in off_dec["data"]["recommendation"]["current_comparison"]["all_differences"]
    }
    prep_hits = 0
    for prep_key in ("scheduled_setup_hours", "deferred_setup_hours", "scheduled_processing_hours"):
        entry = off_diffs.get(prep_key)
        if entry is None or entry["value"] in (None, 0):
            continue
        prep_supports = [s for s in entry["supporting_refs"] if s["kind"] == "preparation"]
        assert prep_supports, (prep_key, entry)
        prep_hits += 1
        if prep_key.startswith("scheduled_") and entry["state"] == "different_coverage":
            assert "涉及变动的工序及已保存的工时见明细。" in entry["text"]
            assert "推荐方案未安排工序" not in entry["text"]
        for sup in prep_supports:
            dq = sup["drill"]["detail_query"]
            assert dq["size"] == 20 and dq["sort"] == "sequence" and dq["order"] == "asc" and dq["page"] >= 1, dq
            prep_resp = client.get(
                f"{SCHED_BASE}/runs/{comp_miss.run_ref}/decision/preparation",
                query_string={**off_q, **dq},
            )
            assert prep_resp.status_code == 200, prep_resp.get_json()
            items = prep_resp.get_json()["data"]["items"]
            assert any(item["operation_ref"] == sup["ref"] for item in items), (prep_key, sup, items)
    assert prep_hits > 0, off_diffs

    off_as_of = off_dec["meta"]["as_of"]
    case.clock.advance(minutes=5)
    off_xlsx = client.get(
        f"{SCHED_BASE}/runs/{comp_miss.run_ref}/decision/export",
        query_string={**off_q, "as_of": off_as_of, "section": "recommendation", "format": "xlsx"},
    )
    assert off_xlsx.status_code == 200, off_xlsx.data
    assert off_xlsx.headers["X-Workbench-As-Of"] == off_as_of
    wb_off = load_workbook(io.BytesIO(off_xlsx.data), read_only=True, data_only=True)
    try:
        assert _scope_sheet_map(wb_off)["读取时间"] == _as_of_display(off_as_of)
        off_sheet = list(wb_off["工序安排"].iter_rows(values_only=True))
        off_rows = [dict(zip(off_sheet[0], r)) for r in off_sheet[1:]]
        formal_b1 = [r for r in off_rows if r["安排来源类型"] == "排产时的正式计划" and r["批次号"] == "B1"]
        assert formal_b1 and all(r["双方工序都已排齐"] in ("", None) for r in formal_b1), formal_b1
        candidate_b1 = [r for r in off_rows if r["安排来源类型"] == "候选方案" and r["批次号"] == "B1"]
        assert candidate_b1, off_rows
        assert all(r["批次工序安排状态"] == "因缺料暂未安排" and r["双方工序都已排齐"] == "否" for r in candidate_b1), (
            candidate_b1
        )
    finally:
        wb_off.close()


def test_preparation_contribution_second_page_and_reference_side_drill(run_case):
    """R1-A04 + N03: 同批 21 道工序第 21 道在第 2 页（size=20）产生正/负 comparable 准备工时贡献，
    精确页码定位（单点变异将 page 固定为 1 必败）、reference 侧负贡献侧别与导出《推荐说明》一致。"""
    case = run_case
    run_now = datetime(2026, 9, 9, 7, 30, 0)
    adopter = adoption_service(case.conn, clock=lambda: run_now)
    client = decision_api(case)

    case.batch("B_PAGE", due_date="2026-09-25")
    page_op_ids = [
        case.operation(
            "B_PAGE",
            seq=seq,
            setup_us=600_000_000 if seq == 21 else 60_000_000,
            unit_us=60_000_000,
        )
        for seq in range(1, 22)
    ]
    case.conn.commit()
    by_id = WorkbenchPlanIdentityRepository(case.conn).operation_refs_by_ids(page_op_ids)
    expected_refs = [by_id[op_id] for op_id in page_op_ids]
    op21_id = page_op_ids[-1]
    op21_ref = expected_refs[-1]
    b_page_ref = case.ref("batch", "B_PAGE")

    def _run_and_recommend(key: str, *, start_date: str):
        bundle_p = case.prepare_bundle(
            key=key,
            settings=case.settings("B_PAGE", start_date=start_date, end_date="2026-09-25"),
        )
        comp_p = WorkbenchRunWorker(str(case.path), clock=lambda: run_now, solve_host=SHARED_SOLVE_HOST).execute_bundle(
            bundle_p
        )
        assert comp_p.state == "complete" and comp_p.public_head["candidates"], comp_p
        sum_p = client.get(f"{SCHED_BASE}/runs/{comp_p.run_ref}/decision/summary").get_json()["data"]
        rec_p = sum_p["selection_basis"]["selected_candidate_ref"]
        return comp_p.run_ref, rec_p

    _, base_rec = _run_and_recommend("suite-prep-p2-base-0001", start_date="2026-09-09")
    p_base = adopter.preview(base_rec)
    assert p_base["validation"]["can_adopt"] is True, p_base
    adopter.adopt(base_rec, "suite-prep-p2-adopt-01", INTENT)

    # 1) 正贡献（第 21 道准备工时 10min -> 30min，selected 侧）
    case.conn.execute("UPDATE BatchOperations SET setup_us=? WHERE id=?", (1_800_000_000, op21_id))
    case.conn.commit()
    pos_run_ref, pos_rec = _run_and_recommend("suite-prep-p2-pos-0001", start_date="2026-09-10")

    # 2) 采用正贡献方案后降回 5min，构造负贡献（30min -> 5min，reference 侧）
    p_pos = adopter.preview(pos_rec)
    assert p_pos["validation"]["can_adopt"] is True, p_pos
    adopter.adopt(pos_rec, "suite-prep-p2-adopt-02", INTENT)
    case.conn.execute("UPDATE BatchOperations SET setup_us=? WHERE id=?", (300_000_000, op21_id))
    case.conn.commit()
    neg_run_ref, neg_rec = _run_and_recommend("suite-prep-p2-neg-0001", start_date="2026-09-11")

    for run_ref_p, cand_ref_p, expected_positive, expected_side, expected_side_cn in (
        (pos_run_ref, pos_rec, True, "selected", "推荐方案"),
        (neg_run_ref, neg_rec, False, "reference", "对比基准"),
    ):
        q_p = {"comparison_mode": "admission_official", "selected_candidate_ref": cand_ref_p}
        dec_p = client.get(f"{SCHED_BASE}/runs/{run_ref_p}/decision", query_string=q_p).get_json()
        diffs_p = {
            row["metric_key"]: row for row in dec_p["data"]["recommendation"]["current_comparison"]["all_differences"]
        }
        entry_p = diffs_p["scheduled_setup_hours"]
        assert entry_p["state"] == "comparable", entry_p
        assert (entry_p["value"] > 0) is expected_positive and entry_p["value"] != 0, entry_p
        sup_p = next((s for s in entry_p["supporting_refs"] if s["kind"] == "preparation"), None)
        assert sup_p is not None and sup_p["ref"] == op21_ref, entry_p
        assert sup_p["side"] == expected_side, sup_p
        dq_p = sup_p["drill"]["detail_query"]
        assert dq_p == {
            "batch_ref": b_page_ref,
            "allocation_state": "new_schedule",
            "work_scope": "all",
            "sort": "sequence",
            "order": "asc",
            "page": 2,
            "size": 20,
        }, dq_p

        page2_resp = client.get(f"{SCHED_BASE}/runs/{run_ref_p}/decision/preparation", query_string={**q_p, **dq_p})
        assert page2_resp.status_code == 200, page2_resp.get_json()
        page2_data = page2_resp.get_json()["data"]
        assert page2_data["page"]["number"] == 2
        assert page2_data["page"]["total"] == 21
        assert [r["operation_ref"] for r in page2_data["items"]] == expected_refs[20:], page2_data["items"]

        page1_resp = client.get(
            f"{SCHED_BASE}/runs/{run_ref_p}/decision/preparation",
            query_string={**q_p, **dq_p, "page": 1},
        )
        assert page1_resp.status_code == 200, page1_resp.get_json()
        page1_data = page1_resp.get_json()["data"]
        assert page1_data["page"]["number"] == 1
        assert page1_data["page"]["total"] == 21
        assert [r["operation_ref"] for r in page1_data["items"]] == expected_refs[:20], page1_data["items"]

        dec_p_as_of = dec_p["meta"]["as_of"]
        case.clock.advance(minutes=5)
        exp_p = client.get(
            f"{SCHED_BASE}/runs/{run_ref_p}/decision/export",
            query_string={**q_p, "as_of": dec_p_as_of, "section": "recommendation", "format": "xlsx"},
        )
        assert exp_p.status_code == 200, exp_p.data
        assert exp_p.headers["X-Workbench-As-Of"] == dec_p_as_of
        wb_p = load_workbook(io.BytesIO(exp_p.data), read_only=True, data_only=True)
        try:
            assert _scope_sheet_map(wb_p)["读取时间"] == _as_of_display(dec_p_as_of)
            exp_sheet = list(wb_p["推荐说明"].iter_rows(values_only=True))
            exp_rows = [dict(zip(exp_sheet[0], r)) for r in exp_sheet[1:]]
            assert {r["读取时间"] for r in exp_rows} == {_as_of_display(dec_p_as_of)}
            support_rows = [r for r in exp_rows if r["记录类型"] == "关联依据" and r["名称"] == entry_p["label"]]
            assert support_rows, exp_rows
            assert any(
                r["相关明细侧别"] == expected_side_cn and r["关联依据"] == sup_p["label"] for r in support_rows
            ), support_rows
        finally:
            wb_p.close()


def test_scheduling_preferences_save_and_stale_digest_rejection(pf):
    def _read():
        resp = pf.get(PREF_ROOT)
        assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-store"
        return resp.get_json()["data"]

    initial = _read()
    digest = initial["config_digest"]
    pref_input = pf_payload(pf, hold_window=None, material_strategy="stage")
    first = pf.post(
        PREF_ROOT,
        json={"request_key": "suite-pref-save-0001", "input": {**pref_input, "expected_config_digest": digest}},
    )
    assert first.status_code == 200, first.get_json()
    assert first.get_json()["result"] == "committed" and first.get_json().get("receipt_ref")

    stale = pf.post(
        PREF_ROOT,
        json={"request_key": "suite-pref-save-0002", "input": {**pref_input, "expected_config_digest": digest}},
    )
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "stale_write"

    after = _read()
    assert after["input"]["material_strategy"] == "stage" and after["config_digest"] != digest


@pytest.fixture(scope="module")
def _history_template(tmp_path_factory):
    with four_source_case(tmp_path_factory.mktemp("suite-a-history-tpl")) as case:
        yield case


def test_decision_history_timelines_metrics_and_exports(_history_template, tmp_path):
    case: Any = copy_case(_history_template, tmp_path)
    expected_baseline_labels = {
        ("trial_adoption", "candidate"): "试调原方案",
        ("trial_adoption", "plan"): "试调原正式计划",
    }
    change_keys = ("changed_operation_count", "machine_change_count")
    metric_keys = ["overdue_count", *change_keys]
    try:
        with case.app.app_context():
            # F06: 基于当前正式计划新跑一轮并手工采用非推荐卡，核对历史页面与导出按本轮真正推荐候选身份判定对比基准标签
            manual_run_ref, _ = compute(case, key="history-manual-non-rec-run-01")
            manual_header = json.loads(
                case.conn.execute(
                    "SELECT header_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (manual_run_ref,)
                ).fetchone()[0]
            )
            manual_rec_ref = manual_header["selection"]["selected_candidate_ref"]
            non_rec_cand = next(row for row in manual_header["candidates"] if row["candidate_ref"] != manual_rec_ref)
            non_rec_adopted = adopt_candidate(case, non_rec_cand["candidate_ref"], key="history-manual-non-rec-0001")
            non_rec_receipt_ref = non_rec_adopted["receipt_ref"]

            run_headers = {
                row[0]: json.loads(row[1])
                for row in case.conn.execute("SELECT run_ref, header_json FROM WorkbenchRunDecisionReadModels")
            }
            recommended_by_run = {rref: hdr["selection"]["selected_candidate_ref"] for rref, hdr in run_headers.items()}
            candidate_labels = {
                cand["candidate_ref"]: cand["label"] for hdr in run_headers.values() for cand in hdr["candidates"]
            }

            client = history_api(case)
            official_resp = history_read(client, timeline="official", metric_keys=metric_keys)
            official = official_resp["data"]
            assert official["entries"]
            run_resp = history_read(client, timeline="run", metric_keys=metric_keys)
            run_timeline = run_resp["data"]
            assert run_timeline["entries"]

            # a) 改动类指标必须带可读中文对比基准标签（依本轮真正推荐候选身份判定，含手工采用非推荐卡），且导出无 48 位引用
            official_expected_baselines: Dict[Tuple[str, str], str] = {}
            rush_card_hits = 0
            manual_non_rec_hits = 0
            for timeline_name, entries in (("official", official["entries"]), ("run", run_timeline["entries"])):
                for entry in entries:
                    for key in change_keys:
                        metric = entry["metrics"][key]
                        baseline = metric["comparison_baseline"]
                        kind = entry["source_kind"]
                        base_kind, _, base_ref = baseline.partition(":")
                        if kind in ("run", "candidate_adoption") and base_kind == "candidate":
                            entry_run_ref = entry["identity"]["run_ref"]
                            if base_ref == recommended_by_run[entry_run_ref]:
                                expected_label = "本次排产推荐方案"
                            else:
                                expected_label = candidate_labels[base_ref]
                                rush_card_hits += 1
                            if kind == "candidate_adoption" and entry["identity"]["receipt_ref"] == non_rec_receipt_ref:
                                assert entry["identity"]["candidate_ref"] == non_rec_cand["candidate_ref"]
                                assert entry["identity"]["candidate_ref"] != manual_rec_ref
                                manual_non_rec_hits += 1
                        else:
                            expected_label = expected_baseline_labels[(kind, base_kind)]
                        label = metric["comparison_baseline_label"]
                        assert label == expected_label, (timeline_name, entry["entry_ref"], key, baseline, label)
                        assert not _HEX48_RE.search(label)
                        if timeline_name == "official":
                            official_expected_baselines[(entry["entry_ref"], key)] = expected_label
            assert rush_card_hits > 0
            assert manual_non_rec_hits == len(change_keys)
            assert len(official_expected_baselines) == len(official["entries"]) * len(change_keys)

            official_meta = official_resp["meta"]
            entries_query = {
                "timeline": "official",
                "metric_keys": ",".join(metric_keys),
                "section": "entries",
                "as_of": official_meta["as_of"],
                "source_stamp": official_meta["source_stamp"],
            }
            csv_entries = client.get(HISTORY_BASE + "/export", query_string={**entries_query, "format": "csv"})
            xlsx_entries = client.get(HISTORY_BASE + "/export", query_string={**entries_query, "format": "xlsx"})
            for resp in (csv_entries, xlsx_entries):
                assert resp.status_code == 200 and len(resp.data) > 0
                assert resp.headers["X-Workbench-As-Of"] == official_meta["as_of"]
                assert {k for k in resp.headers.keys() if k.startswith("X-Workbench-")} == {
                    "X-Workbench-As-Of",
                    "X-Workbench-Export-Version",
                    "X-Workbench-Row-Count",
                }

            csv_entry_rows = list(csv.reader(io.StringIO(csv_entries.data.decode("utf-8-sig"))))
            wb_entries = load_workbook(io.BytesIO(xlsx_entries.data), read_only=True)
            try:
                sheet_entries = wb_entries["历史记录"]
                entry_headers = list(next(sheet_entries.iter_rows(min_row=1, max_row=1, values_only=True)))
                xlsx_entry_rows = [
                    entry_headers,
                    *[
                        list(r)
                        for r in sheet_entries.iter_rows(min_row=2, max_col=len(entry_headers), values_only=True)
                    ],
                ]
            finally:
                wb_entries.close()

            for table_rows in (csv_entry_rows, xlsx_entry_rows):
                headers, data_rows = table_rows[0], table_rows[1:]
                assert data_rows
                idx_entry = headers.index("历史记录编号")
                idx_kind = headers.index("记录类型")
                idx_metric = headers.index("指标标识")
                idx_base = headers.index("对比基准")
                seen_change_labels: Dict[Tuple[str, str], str] = {}
                seen_change_rows = 0
                for row in data_rows:
                    base_val = row[idx_base]
                    if base_val not in (None, ""):
                        base_text = str(base_val)
                        assert not base_text.startswith(("candidate:", "plan:")), base_text
                        assert not _HEX48_RE.search(base_text), base_text
                    if row[idx_kind] == "指标值" and row[idx_metric] in change_keys:
                        pair = (str(row[idx_entry]), str(row[idx_metric]))
                        assert pair in official_expected_baselines, (pair, row)
                        assert str(base_val) == official_expected_baselines[pair], (pair, base_val, row)
                        seen_change_labels[pair] = str(base_val)
                        seen_change_rows += 1
                assert seen_change_rows == len(official_expected_baselines)
                assert seen_change_labels == official_expected_baselines

            # b) 双记录同条件对比读取与导出：display_value、工种资格标签、零 48 位引用泄漏、hold_window 中文
            pair_params = {
                "timeline": "run",
                "metric_keys": metric_keys,
                "comparison": "same_conditions",
                "reference_run_ref": case.history_refs["run_ref"],
                "selected_entry_ref": "run:" + case.history_refs["second_run_ref"],
            }
            cond_rows = []
            pair_meta: Dict[str, Any] = {}
            page = 1
            while True:
                pair_resp = history_read(client, **pair_params, condition_page=page, condition_size=50)
                if page == 1:
                    pair_meta = pair_resp["meta"]
                cond = pair_resp["data"]["comparison"]["conditions"]
                cond_rows.extend(cond["rows"])
                if not cond["page"]["has_more"]:
                    break
                page += 1
            assert cond_rows

            ref_fields = ("part_no", "op_type_id", "machine_id", "operator_id", "resource_ref")
            ref_hits = {field: 0 for field in ref_fields}
            for row in cond_rows:
                field = row["field"]
                if field not in ref_hits:
                    continue
                for side_key in ("before", "after"):
                    side = row[side_key]
                    if side["present"] and side["state"] == "known" and side["value"] is not None:
                        display = side["display_value"]
                        assert isinstance(display, str) and " · " in display, (field, side)
                        assert not _HEX48_RE.search(display), (field, display)
                        ref_hits[field] += 1
            assert all(count > 0 for count in ref_hits.values()), ref_hits

            skill_rows = [row for row in cond_rows if row["field"] == "work_type_eligible"]
            assert skill_rows
            for row in skill_rows:
                entity_label = row["entity"]["label"]
                assert " / T1 · Turning" in entity_label and not _HEX48_RE.search(entity_label), entity_label

            export_pair_query = {
                "timeline": "run",
                "metric_keys": ",".join(metric_keys),
                "comparison": "same_conditions",
                "reference_run_ref": case.history_refs["run_ref"],
                "selected_entry_ref": "run:" + case.history_refs["second_run_ref"],
                "as_of": pair_meta["as_of"],
                "source_stamp": pair_meta["source_stamp"],
            }
            csv_cond = client.get(
                HISTORY_BASE + "/export",
                query_string={**export_pair_query, "section": "conditions", "format": "csv"},
            )
            xlsx_all = client.get(
                HISTORY_BASE + "/export",
                query_string={**export_pair_query, "section": "all", "format": "xlsx"},
            )
            for resp in (csv_cond, xlsx_all):
                assert resp.status_code == 200 and len(resp.data) > 0
                assert resp.headers["X-Workbench-As-Of"] == pair_meta["as_of"]
                assert {k for k in resp.headers.keys() if k.startswith("X-Workbench-")} == {
                    "X-Workbench-As-Of",
                    "X-Workbench-Export-Version",
                    "X-Workbench-Row-Count",
                }

            csv_cond_rows = list(csv.reader(io.StringIO(csv_cond.data.decode("utf-8-sig"))))
            wb_all = load_workbook(io.BytesIO(xlsx_all.data), read_only=True)
            try:
                sheet_cond = wb_all["生产条件"]
                cond_headers = list(next(sheet_cond.iter_rows(min_row=1, max_row=1, values_only=True)))
                xlsx_cond_rows = [
                    cond_headers,
                    *[list(r) for r in sheet_cond.iter_rows(min_row=2, max_col=len(cond_headers), values_only=True)],
                ]
            finally:
                wb_all.close()

            for table_rows in (csv_cond_rows, xlsx_cond_rows):
                headers, data_rows = table_rows[0], table_rows[1:]
                assert data_rows
                idx_field = headers.index("对比项")
                idx_before = headers.index("对比基准保存值")
                idx_after = headers.index("当前记录保存值")
                hold_hits = 0
                for row in data_rows:
                    for cell in (row[idx_before], row[idx_after]):
                        if cell not in (None, ""):
                            assert not _HEX48_RE.search(str(cell)), row
                    if row[idx_field] == "不重排时段":
                        hold_hits += 1
                        for cell in (row[idx_before], row[idx_after]):
                            text = str(cell)
                            assert not text.startswith("{") and (text == "不设" or " 至 " in text), row
                assert hold_hits > 0
    finally:
        case.conn.close()


def test_decision_history_trial_entry_cache_reuses_byte_pool_with_zero_slots(_history_template, tmp_path, monkeypatch):
    """试调历史按永久 scenario_ref 缓存于 96 MiB 字节池（0 快照槽增长），同参数二次读取零调用 _read_trial。"""
    case: Any = copy_case(_history_template, tmp_path)
    try:
        client = history_api(case)
        cache = get_read_cache(case.app)
        assert len(cache._snapshots) == 0

        calls = 0
        original_read_trial = HistoryReader._read_trial

        def spy_read_trial(self, ref):
            nonlocal calls
            calls += 1
            return original_read_trial(self, ref)

        monkeypatch.setattr(HistoryReader, "_read_trial", spy_read_trial)
        query = {
            "timeline": "official",
            "metric_keys": ["overdue_count", "makespan_hours", "machine_utilization_ratio"],
        }

        first = history_read(client, **query)
        assert any(entry["source_kind"] == "trial_adoption" for entry in first["data"]["entries"])
        assert calls > 0
        assert len(cache._snapshots) == 0
        assert len(cache._entries) > 0

        calls = 0
        second = history_read(client, **query)
        assert calls == 0
        assert second["data"] == first["data"]
        assert len(cache._snapshots) == 0
    finally:
        case.conn.close()


def test_run_jobs_http_preview_accept_and_status_read(run_case):
    case = run_case
    rt = WorkbenchRunRuntime(case.app)
    rt._ready = True
    case.app.config["WORKBENCH_RUN_JOBS_ENABLED"] = True
    case.app.extensions["workbench_run_dispatcher"] = rt
    bp = Blueprint("suite_a_jobs", __name__)
    register_scheduling_job_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind():
        g.db = case.conn

    client = case.app.test_client()
    evaluated_at = datetime(2026, 9, 9, 7, 30)
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1"), material_day=evaluated_at.date().isoformat(), evaluated_at=evaluated_at
    )
    input_ref = issue_preflight_input_token(prepared)
    prev = client.post(SCHED_BASE + "/runs/preview", json={"input_ref": input_ref})
    assert prev.status_code == 200, prev.get_json()
    assert prev.get_json()["data"]["capabilities"].get("scheduling.run") is True

    acc = client.post(
        SCHED_BASE + "/runs",
        json={"request_key": "suite-run-http-accept01", "input_ref": input_ref},
    )
    assert acc.status_code == 202, acc.get_json()
    run_ref = acc.get_json()["run_ref"]
    status_resp = client.get(f"{SCHED_BASE}/runs/{run_ref}")
    assert status_resp.status_code == 200
    assert status_resp.get_json()["data"]["run_ref"] == run_ref
    assert status_resp.get_json()["data"]["state"] == "queued"

    # A3: 正式参考工作区保留运行/候选不存在（404）与纯内存未落盘运行（404）拒绝契约
    _, other_cands = compute(case, case.settings("B1"), key="suite-run-http-other-0001")
    other_cand = other_cands[0]
    dec_client = decision_api(SimpleNamespace(app=make_isolated_app("suite-a-ref-ws-ro"), path=case.path))
    missing_run_ref = "0" * 48
    missing_cand_ref = "f" * 48
    r_no_run = dec_client.get(
        f"{SCHED_BASE}/runs/{missing_run_ref}/decision/reference-workspace",
        query_string={"selected_candidate_ref": other_cand},
    )
    assert r_no_run.status_code == 404 and r_no_run.get_json()["error"]["code"] == "entity_not_found"
    r_queued_foreign = dec_client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={"selected_candidate_ref": other_cand},
    )
    assert r_queued_foreign.status_code == 404 and r_queued_foreign.get_json()["error"]["code"] == "entity_not_found"
    r_queued_missing_cand = dec_client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={"selected_candidate_ref": missing_cand_ref},
    )
    assert (
        r_queued_missing_cand.status_code == 404
        and r_queued_missing_cand.get_json()["error"]["code"] == "entity_not_found"
    )


def test_a01_unfinished_run_gate_terminal_transition_and_clock_rollback_exports(run_case):
    """A01 + N11: 纯内存 queued → Phase 2 solving 零落盘 → 真实 Go 终态原子落盘迁移，叠加校时回拨 4 分钟导出。"""
    case = run_case
    client = decision_api(case)
    rt = WorkbenchRunRuntime(case.app)
    rt._ready = True
    rsvc = run_service(case.conn, input_consumed=rt.is_input_consumed)
    input_ref = case.intent()
    accepted = rsvc.accept(input_ref, "suite-a01-lifecycle-0001", runtime=rt)
    run_ref = accepted["run_ref"]
    bundle = rt._slot.bundle
    assert bundle is not None

    def _assert_unfinished_memory_only() -> None:
        mem = rt.get_memory_run_status(run_ref)
        assert mem is not None and mem["candidates"] == []
        assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()[0] == 0
        for url, qs in (
            (f"{SCHED_BASE}/runs/{run_ref}/decision/summary", {}),
            (f"{SCHED_BASE}/runs/{run_ref}/decision", {}),
            (f"{SCHED_BASE}/runs/{run_ref}/decision/process", {}),
            (f"{SCHED_BASE}/runs/{run_ref}/decision/export", {"section": "overview", "format": "csv"}),
        ):
            resp = client.get(url, query_string=qs)
            assert resp.status_code == 404 and resp.get_json()["error"]["code"] == "entity_not_found"

    # 1) 受理后（queued）纯内存态，SQLite 零行，决策端点 404
    _assert_unfinished_memory_only()

    # 2) Phase 2 on_started（尚未进入 Phase 3 落盘）仍保持 SQLite 零行，随后真 Go 求解并一次原子落盘
    running_checked = []

    def _observe_started(_started_at: str) -> None:
        _assert_unfinished_memory_only()
        running_checked.append(True)

    worker_clock = datetime(2026, 9, 9, 10, 30, 0)
    finished = WorkbenchRunWorker(
        str(case.path), clock=lambda: worker_clock, solve_host=SHARED_SOLVE_HOST
    ).execute_bundle(bundle, on_started=_observe_started)
    assert running_checked == [True]
    assert finished.state == "complete" and finished.public_head["candidates"]
    cand_ref = finished.public_head["candidates"][0]["candidate_ref"]
    finished_at = datetime.fromisoformat(finished.public_head["finished_at"])

    # 3) 终态后模拟本机校时回拨 4 分钟读首包 T0，再推进 10 分钟后执行 B1/B2 CSV 与 XLSX 导出（均须 200 且保 T0）
    t0_dt = finished_at - timedelta(minutes=4)
    case.clock.now = t0_dt
    sum_done = client.get(f"{SCHED_BASE}/runs/{run_ref}/decision/summary")
    assert sum_done.status_code == 200, sum_done.get_json()
    sum_done_json = sum_done.get_json()
    assert sum_done_json["data"]["run"]["state"] == "complete"
    assert sum_done_json["data"]["catalog_complete"] is True
    assert len(sum_done_json["data"]["candidates"]) >= 1
    t0_iso = sum_done_json["meta"]["as_of"]
    assert t0_iso == t0_dt.isoformat(timespec="seconds")
    t0_display = _as_of_display(t0_iso)

    cand_ws = client.get(f"{SCHED_BASE}/candidates/{cand_ref}/workspace")
    assert cand_ws.status_code == 200, cand_ws.get_json()
    assert cand_ws.get_json()["meta"]["as_of"] == t0_iso

    # 终态全量决策与过程可读
    assert client.get(f"{SCHED_BASE}/runs/{run_ref}/decision").status_code == 200
    assert client.get(f"{SCHED_BASE}/runs/{run_ref}/decision/process").status_code == 200

    # 推进 10 分钟至 T1，核 B1 候选 & B2 推荐 CSV/XLSX 响应头与文件内读取时间均为 T0
    case.clock.advance(minutes=10)
    b1_csv = client.get(f"{SCHED_BASE}/candidates/{cand_ref}/export", query_string={"as_of": t0_iso, "format": "csv"})
    assert b1_csv.status_code == 200 and b1_csv.headers["X-Workbench-As-Of"] == t0_iso
    b1_csv_rows = list(csv.DictReader(io.StringIO(b1_csv.data.decode("utf-8-sig"))))
    assert len(b1_csv_rows) == int(b1_csv.headers["X-Workbench-Row-Count"]) > 0
    assert {r["读取时间"] for r in b1_csv_rows} == {t0_display}

    b1_xlsx = client.get(f"{SCHED_BASE}/candidates/{cand_ref}/export", query_string={"as_of": t0_iso, "format": "xlsx"})
    assert b1_xlsx.status_code == 200 and b1_xlsx.headers["X-Workbench-As-Of"] == t0_iso
    wb_b1 = load_workbook(io.BytesIO(b1_xlsx.data), read_only=True, data_only=True)
    try:
        b1_rows = list(wb_b1["候选任务"].iter_rows(values_only=True))
        b1_dicts = [dict(zip(b1_rows[0], r)) for r in b1_rows[1:]]
        assert len(b1_dicts) == int(b1_xlsx.headers["X-Workbench-Row-Count"]) > 0
        assert {r["读取时间"] for r in b1_dicts} == {t0_display}
    finally:
        wb_b1.close()

    b2_csv = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cand_ref,
            "as_of": t0_iso,
            "section": "recommendation",
            "format": "csv",
        },
    )
    assert b2_csv.status_code == 200 and b2_csv.headers["X-Workbench-As-Of"] == t0_iso
    b2_csv_rows = list(csv.DictReader(io.StringIO(b2_csv.data.decode("utf-8-sig"))))
    assert len(b2_csv_rows) == int(b2_csv.headers["X-Workbench-Row-Count"]) > 0
    assert {r["读取时间"] for r in b2_csv_rows} == {t0_display}

    b2_xlsx = client.get(
        f"{SCHED_BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cand_ref,
            "as_of": t0_iso,
            "section": "recommendation",
            "format": "xlsx",
        },
    )
    assert b2_xlsx.status_code == 200 and b2_xlsx.headers["X-Workbench-As-Of"] == t0_iso
    wb_b2 = load_workbook(io.BytesIO(b2_xlsx.data), read_only=True, data_only=True)
    try:
        assert _scope_sheet_map(wb_b2)["读取时间"] == t0_display
        b2_rec_rows = list(wb_b2["推荐说明"].iter_rows(values_only=True))
        b2_rec_dicts = [dict(zip(b2_rec_rows[0], r)) for r in b2_rec_rows[1:]]
        assert b2_rec_dicts and {r["读取时间"] for r in b2_rec_dicts} == {t0_display}
    finally:
        wb_b2.close()


def test_exact_microsecond_makespan_ratio_gate_and_range_facts_contract():
    """P01 + F01: 正式侧 makespan_hours 附精确 value_us、历史门控与范围变更判定走微秒整数。"""
    t0 = datetime(2026, 9, 10, 8, 0, 0)
    t1 = datetime(2026, 9, 10, 8, 20, 0, 1)  # 1,200,000,001 us
    official_values, _cov = project_official_core_metrics(
        [{"row_ref": "r-1", "operation_ref": "op-1"}],
        {"op-1"},
        set(),
        True,
        [],
        empty_delivery_summary(),
        task_intervals={"r-1": (t0, t1)},
        closed_out_refs=set(),
    )
    assert official_values["makespan_hours"]["value_us"] == 1_200_000_001
    assert official_values["makespan_hours"]["value"] == us_to_hours(1_200_000_001)

    makespan_def = METRIC_DEFINITIONS_BY_KEY["makespan_hours"]
    before_mk = {
        "value": us_to_hours(1_200_000_000),
        "value_us": 1_200_000_000,
        "state": "complete",
        "unknown_count": 0,
        "known_count": 1,
        "total_count": 1,
        "unit": makespan_def["unit"],
        "metric_version": makespan_def["metric_version"],
        "scope": makespan_def["scope"],
        "covered_operation_refs": ["op-1"],
    }
    after_mk = {**before_mk, "value": us_to_hours(1_200_000_001), "value_us": 1_200_000_001}
    assert metric_difference(makespan_def, after_mk, before_mk) == us_to_hours(1)
    mk_gate = gate_history_metric(makespan_def, before_mk, after_mk, production_state="equal", objective_state="equal")
    assert mk_gate["state"] == "comparable"
    assert mk_gate["value"] == us_to_hours(1)
    assert mk_gate["direction"] == "worse"

    util_def = METRIC_DEFINITIONS_BY_KEY["machine_utilization_ratio"]

    def _ratio_metric(num_us: int, den_us: int) -> Dict[str, Any]:
        return {
            "value": num_us / den_us,
            "numerator_hours": us_to_hours(num_us),
            "denominator_hours": us_to_hours(den_us),
            "numerator_us": num_us,
            "denominator_us": den_us,
            "state": "complete",
            "unknown_count": 0,
            "known_count": 1,
            "total_count": 1,
            "unit": util_def["unit"],
            "metric_version": util_def["metric_version"],
            "scope": util_def["scope"],
            "covered_resource_refs": ["res-m1"],
        }

    def _capacity_metric(cap_us: int) -> Dict[str, Any]:
        hours = us_to_hours(cap_us)
        return {
            "value": hours,
            "value_us": cap_us,
            "known_subtotal": hours,
            "state": "complete",
            "known_count": 1,
            "unknown_count": 0,
            "total_count": 1,
            "covered_resource_refs": ["res-m1"],
        }

    before_ratio = _ratio_metric(4 * HOUR_US, 8 * HOUR_US)
    after_ratio = _ratio_metric(4 * HOUR_US, 8 * HOUR_US + 1)
    ratio_gate = gate_history_metric(
        util_def, before_ratio, after_ratio, production_state="equal", objective_state="equal"
    )
    assert ratio_gate["state"] == "different_coverage"
    assert ratio_gate["reason"]["code"] == "history_resource_capacity_changed"

    # _extract_range_facts 使用 value_us 感知 1us 容量变化，不受浮点 value 舍入遮蔽
    base_cap = _capacity_metric(8 * HOUR_US)
    facts_a = _extract_range_facts({"machine_available_hours": base_cap, "operator_available_hours": base_cap})
    facts_b = _extract_range_facts(
        {
            "machine_available_hours": _capacity_metric(8 * HOUR_US + 1),
            "operator_available_hours": base_cap,
        }
    )
    before_us = facts_a["machine_available_hours"]["value_us"]
    after_us = facts_b["machine_available_hours"]["value_us"]
    assert (before_us, after_us) == (8 * HOUR_US, 8 * HOUR_US + 1)
    assert after_us - before_us == 1
    assert facts_a["operator_available_hours"]["value_us"] == 8 * HOUR_US
    assert facts_b["operator_available_hours"]["value_us"] == 8 * HOUR_US
