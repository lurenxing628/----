"""Retained source facts own decoded rows and their source number; old report replay reuses saved numbers."""

import logging

import pytest

from core.infrastructure.database import ensure_schema_on_connection, get_connection
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_execution import ProductionReport
from core.models.workbench_field_report_source import PreparedFieldReportSource
from core.models.workbench_resource_file_source import PreparedImportSource
from core.services.execution.projection import generated_report_content_index, project_execution
from core.services.workbench.execution.field_file_cohort import FieldFileTargets
from core.services.workbench.execution.field_report_files import FieldReportFileService, PreviewPresentation
from tests.workbench.plan_catalog_support import ensure_history_head


def test_prepared_import_retains_parsed_facts():
    request = {"format": "csv", "mode": "upsert", "scope": {}}
    decoded = [{"value": True}]
    notices = [{"details": ["extra sheet"]}]
    source = PreparedImportSource.build(request, decoded, notices)
    rows, kept = source.parsed()
    assert rows is decoded and kept is notices
    checked = source.request()
    preview = AtomicActionPreview.build("material.import", checked, [{"result": "new"}], source=source)
    assert "file_sha256" not in checked
    assert preview.source is source


_TASK_REF = "a" * 48
_AMBIGUOUS = "内容相同的导入报工无法唯一对应，请填写原报工编号。"


def _report_row(row=2, report_no="", *, operation_ref=""):
    """一行按模板解码出来的报工：当前任务的身份列（含工序永久编号）齐全，设备人员留空。不填完工时间（未完工分次报工），
    同工序同内容的几条旧导入报工才不会因报工时段重叠而不合法。"""
    return {"row": row, "values": {"report_no": report_no, "batch_id": "B1", "operation_label": "1 Turning",
            "completed_quantity": 1, "actual_start": "2026-10-01T08:00:00", "actual_end": None,
            "effective_processing_hours": 1.0, "machine_label": "", "operator_label": "", "remark": "original",
            "task_ref": _TASK_REF, "operation_scope": "共同工序", "piece_id": "", "operation_ref": operation_ref},
            "errors": []}


def _targets(operation_ref: str, reports=(), *, generated_excel_report_nos=()):
    """文件里唯一的任务编号是这道批量 10 件的自制共同工序在当前正式计划里的在用任务；空单号内容索引由生产聚合按
    ``reports`` 真实算出。"""
    operation = {"operation_ref": operation_ref, "id": 1, "identity_active": True, "source": "internal",
                 "piece_id": None, "batch_quantity": 10}
    execution = project_execution(operation, list(reports), current_task_ref=_TASK_REF,
                                  comparison_task_ref=None, plan_identity=None,
                                  open_pause=None, finish_estimate=None, has_effective_pause=False)
    generated = frozenset(generated_excel_report_nos)
    active_rows = [{"report_no_generated": 1 if report.report_no in generated else 0} for report in reports]
    source = {"task_ref": _TASK_REF, "operation_ref": operation_ref, "batch_id": "B1", "seq": 1,
              "op_type_name": "Turning", "piece_id": None}
    return FieldFileTargets(
        sources={_TASK_REF: source},
        current_tasks={operation_ref: _TASK_REF},
        content_indexes={operation_ref: generated_report_content_index(
            {"active_reports": {operation_ref: active_rows}, "projections": {operation_ref: execution}},
            operation_ref,
        )},
        before_projections={operation_ref: execution},
    )


def _saved_report(operation_ref: str, report_no: str, payload: dict, *, seed: str = "1") -> ProductionReport:
    return ProductionReport(
        report_ref=seed * 48,
        report_no=report_no,
        operation_ref=operation_ref,
        recorded_against_task_ref=_TASK_REF,
        recorded_against_plan_ref="1" * 48,
        source=payload["source"],
        actual_start=payload.get("actual_start"),
        actual_end=payload.get("actual_end"),
        completed_quantity=payload.get("completed_quantity"),
        effective_processing_hours=payload.get("effective_processing_hours"),
        actual_machine_ref=payload.get("actual_machine_ref"),
        actual_operator_ref=payload.get("actual_operator_ref"),
        remark=payload.get("remark", ""),
        recorded_at="2026-10-01T09:00:00",
        revision_ref=seed * 47 + "a",
        temporary_cover=False,
    )


def _old_import(operation_ref: str, prefix: str, *, seed: str = "1") -> ProductionReport:
    """早先空单号导入存下的一条报工：内容和 ``_report_row`` 一样，编号由系统自动生成。"""
    return _saved_report(
        operation_ref,
        "BG-X-" + prefix * 32 + "-2",
        {**_report_row()["values"], "source": "excel"},
        seed=seed,
    )


@pytest.fixture(name="service")
def _service():
    conn = get_connection(":memory:")
    try:
        ensure_schema_on_connection(conn, logging.getLogger(__name__))
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P1', 'Part 1')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B1', 'P1', 10)")
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_name, source) "
            "VALUES (1, 'OP1', 'B1', 1, 'Turning', 'internal')"
        )
        conn.commit()
        yield FieldReportFileService(conn, production=None)
    finally:
        conn.close()


def _operation_ref(service: FieldReportFileService) -> str:
    return service.execution_repo.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key='1' AND active=1"
    ).fetchone()[0]


def test_field_source_number_is_stable_and_reuses_one_saved_old_report(service):
    op_ref = _operation_ref(service)
    source = PreparedFieldReportSource.build([_report_row(operation_ref=op_ref)], {})
    proposal, retry = source.parsed()[0], source.parsed()[0]
    proposal["errors"].append({"row": 2, "message": "proposal-only"})
    assert proposal is not retry and retry["errors"] == [] and source.parsed()[0]["errors"] == []
    first_preview = PreviewPresentation()
    first = service._items_from_classified(
        _targets(op_ref), service.classify_source(source), preview=first_preview
    )
    assert first.items == service._items_from_classified(
        _targets(op_ref), service.classify_source(source)
    ).items
    assert first_preview.positions == [2] and first.items[0]["payload"]["report_no"] == "BG-X-" + source.source_ref + "-2"
    assert [row["result"] for row in first.rows] == ["pending"]
    assert first.generated_report_nos == {"BG-X-" + source.source_ref + "-2"}
    old = _saved_report(op_ref, "BG-X-" + "b" * 32 + "-2", first.items[0]["payload"])
    next_source = PreparedFieldReportSource.build([_report_row(operation_ref=op_ref)], {})
    recovered = service._items_from_classified(
        _targets(op_ref, [old], generated_excel_report_nos={old.report_no}),
        service.classify_source(next_source),
    )
    assert [row["row"] for row in recovered.rows] == [2]
    assert all("result" not in row for row in recovered.rows)
    assert recovered.items[0]["payload"]["report_no"] == old.report_no
    assert recovered.generated_report_nos == set()
    # 认回旧生成单的空单号行由文件解析一次交出补齐目标，报工准备不再按单号反推。
    assert first.preloaded.supplement_targets == (None,)
    assert recovered.preloaded.supplement_targets == (old.report_ref,)
    # 手填形如 BG-X-<32hex>-2（不在 generated_excel_report_nos 中）绝不被新空单号行误认回
    manual_bg_x = _saved_report(op_ref, "BG-X-" + "b" * 32 + "-2", first.items[0]["payload"])
    created = service._items_from_classified(
        _targets(op_ref, [manual_bg_x]), service.classify_source(next_source)
    )
    assert created.items[0]["payload"]["report_no"] == "BG-X-" + next_source.source_ref + "-2"
    assert created.generated_report_nos == {"BG-X-" + next_source.source_ref + "-2"}
    supplied = service._items_from_classified(
        _targets(op_ref, [old], generated_excel_report_nos={old.report_no}),
        service.classify_rows([_report_row(report_no="user-report-number", operation_ref=op_ref)], source_ref=next_source.source_ref, parsed_times={}),
    )
    assert supplied.items[0]["payload"]["report_no"] == "user-report-number"
    assert supplied.generated_report_nos == set()


def test_field_source_requires_original_number_for_ambiguous_old_reports(service):
    op_ref = _operation_ref(service)
    first_old, second_old = _old_import(op_ref, "b"), _old_import(op_ref, "c", seed="2")
    preview = PreviewPresentation()
    prepared = service._items_from_classified(
        _targets(op_ref, [first_old, second_old], generated_excel_report_nos={first_old.report_no, second_old.report_no}),
        service.classify_rows([_report_row(operation_ref=op_ref)], source_ref="d" * 32, parsed_times={}),
        preview=preview,
    )
    assert prepared.items == [] and preview.positions == []
    assert [row["result"] for row in prepared.rows] == ["rejected"]
    assert prepared.rows[0]["errors"] == [{"row": 2, "message": _AMBIGUOUS, "code": "invalid_input"}]


def test_field_source_rejects_two_blank_rows_claiming_one_old_report(service):
    """两行空单号内容相同、库里只有一条同内容的旧导入报工：分不清哪行是它，不能把两行合成一条。"""
    op_ref = _operation_ref(service)
    old = _old_import(op_ref, "b")
    preview = PreviewPresentation()
    prepared = service._items_from_classified(
        _targets(op_ref, [old], generated_excel_report_nos={old.report_no}),
        service.classify_rows([_report_row(2, operation_ref=op_ref), _report_row(3, operation_ref=op_ref)], source_ref="d" * 32, parsed_times={}),
        preview=preview,
    )
    assert prepared.items == [] and preview.positions == []
    assert [row["result"] for row in prepared.rows] == ["rejected", "rejected"]
    assert [row["errors"] for row in prepared.rows] == [
        [{"row": number, "message": _AMBIGUOUS, "code": "invalid_input"}] for number in (2, 3)]


def _persist_generated_report(conn, report: ProductionReport) -> None:
    """将测试假定已入库的旧空单号导入报工写入内存库，保持任务投影与 WorkbenchProductionReports 一致。"""
    ensure_history_head(conn, 1, plan_ref=report.recorded_against_plan_ref)
    conn.execute(
        """INSERT INTO WorkbenchProductionReports(
            report_ref, report_no, report_no_generated, operation_ref,
            recorded_against_task_ref, recorded_against_plan_ref, source, recorded_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)""",
        (
            report.report_ref,
            report.report_no,
            report.operation_ref,
            report.recorded_against_task_ref,
            report.recorded_against_plan_ref,
            report.source,
            report.recorded_at,
        ),
    )


def test_field_source_blank_row_beside_explicit_old_number_gets_new_number(service):
    """第 2 行已填那条旧报工的编号，第 3 行同内容留空：旧报工归第 2 行，第 3 行是新报工。"""
    op_ref = _operation_ref(service)
    old = _old_import(op_ref, "b")
    _persist_generated_report(service.execution_repo.conn, old)
    preview = PreviewPresentation()
    prepared = service._items_from_classified(
        _targets(op_ref, [old], generated_excel_report_nos={old.report_no}),
        service.classify_rows([_report_row(2, report_no=old.report_no, operation_ref=op_ref), _report_row(3, operation_ref=op_ref)], source_ref="d" * 32, parsed_times={}),
        preview=preview,
    )
    assert [row["result"] for row in prepared.rows] == ["pending", "pending"] and preview.positions == [2, 3]
    assert [item["payload"]["report_no"] for item in prepared.items] == [old.report_no, "BG-X-" + "d" * 32 + "-3"]
    assert prepared.generated_report_nos == {"BG-X-" + "d" * 32 + "-3"}
