"""Exclusive calibration GET endpoints; the main integrator owns registration."""

from typing import Any, Dict

from flask import g, request, send_file

from core.models.workbench_calibration import DUPLICATE_FILTER_MESSAGE, MAX_RESPONSE_BYTES, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution_input import public_ref
from core.services.workbench import messages
from core.services.workbench.calibration.export import export_calibration
from core.services.workbench.calibration.samples import (
    EMPTY_SELECTED_EXPORT_EVIDENCE,
    populate_selected_revisions,
)
from core.services.workbench.calibration.service import (
    WorkbenchCalibrationService,
    calibration_workspace,
    export_suggestions,
    suggestion_detail,
)
from core.shared.strict_json import load_strict_json
from web.api_responses import encode_json_bytes, query_success, query_success_issued_bytes

from .api_responses import api_endpoint
from .calibration_table import read_calibration_evaluated, register_calibration_table_routes
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    current_snapshot_time,
    issue_read_facts,
    page_integer,
    rebind_read_snapshot,
    resolve_read_snapshot,
)
from .request_json import rejecter, single_value_arguments

_TOO_LARGE = "这次要读的校准明细超过 8 MB，系统没有给出不完整内容。请缩小筛选范围后点「刷新」。"


def _arguments(*, export, detail):
    allowed = {
        "query",
        "part_ref",
        "source",
        "status",
        "deviation",
        "page",
        "size",
        "sort",
        "direction",
        "snapshot_ref",
        "column_filters",
    }
    if export:
        allowed.add("format")
    if not export and not detail:
        # 只有列表接受核对编号：它只问“这条建议在不在当前筛选结果里”，不进筛选范围，也不进快照票绑定。
        allowed.add("check_suggestion_ref")
    single_value_arguments(allowed, message="工时校准的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。")
    fields: Dict[str, Any] = {
        key: value
        for key, value in request.args.items()
        if key not in ("snapshot_ref", "format", "page", "size", "check_suggestion_ref")
    }
    fields.update(
        number=page_integer(request.args.get("page", "1"), max_digits=7),
        size=page_integer(request.args.get("size", "20"), max_digits=7),
    )
    if "column_filters" in fields:
        fields["column_filters"] = load_strict_json(
            fields["column_filters"],
            on_malformed=rejecter("列筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"),
            on_duplicate=rejecter(DUPLICATE_FILTER_MESSAGE),
        )
    query = CalibrationQuery(**fields)
    token = request.args.get("snapshot_ref")
    if (export or detail) and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    check_suggestion_ref = request.args.get("check_suggestion_ref")
    if check_suggestion_ref is not None:
        public_ref(check_suggestion_ref)
    return query, token, check_suggestion_ref


def _list():
    query, token, check_suggestion_ref = _arguments(export=False, detail=False)
    binding = resolve_read_snapshot(token) if token is not None else None
    as_of = binding.as_of_time if binding is not None else current_snapshot_time()
    as_of_text = as_of.isoformat(timespec="seconds")
    chassis, snapshot = read_calibration_evaluated(
        query,
        as_of=as_of,
        token=token,
        binding=binding,
        scope_dict=query.scope(),
    )
    data = calibration_workspace(
        chassis.evaluation,
        query,
        clamp_page=binding is None,
        check_suggestion_ref=check_suggestion_ref,
        generated_at=as_of_text,
    )
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts(query.scope(), chassis.content_fp, as_of=as_of_text),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_message=_TOO_LARGE,
    )


def _export():
    query, token, _ = _arguments(export=True, detail=False)
    format_name = request.args.get("format", "csv")
    if format_name not in ("csv", "xlsx"):
        raise WorkbenchCommandRejected("invalid_input", "只支持 CSV 或 XLSX 格式。", 400)
    binding = resolve_read_snapshot(token)
    as_of = binding.as_of_time
    chassis, snapshot = read_calibration_evaluated(
        query,
        as_of=as_of,
        token=token,
        binding=binding,
        scope_dict=query.scope(),
    )
    assert snapshot is not None
    rows = export_suggestions(chassis.evaluation, query)
    sample_refs = [ref for row in rows for ref in row.sample_refs]
    if sample_refs:
        service = WorkbenchCalibrationService(g.db)

        def bind(content):
            return rebind_read_snapshot(query.scope(), content, token, binding=binding)

        # 只为筛选命中的样本开一次窄续读：先按同一快照编号核对来源没变（变了就是快照过期），再点查它们的报工版本与样本证据。
        with PLAN_READ_SLOTS.slot():
            with service.read_snapshot():
                evidence = service.read_selected_export_evidence(sample_refs, bind_snapshot=bind)
    else:
        # 命中的建议都没有选中样本：第一段读取已按快照编号核对过，不必为空清单再开续读。
        evidence = EMPTY_SELECTED_EXPORT_EVIDENCE
    exported_rows = populate_selected_revisions(rows, evidence, snapshot=snapshot)
    source_constraints = [item.to_dict() for item in chassis.evaluation.source_constraints]
    file = export_calibration(query.scope(), source_constraints, exported_rows, snapshot, format_name)
    response = send_file(
        file.data,
        mimetype=file.content_type,
        as_attachment=True,
        download_name=file.filename,
        max_age=0,
    )
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-As-Of"] = snapshot["as_of"]
    response.headers["X-Workbench-Row-Count"] = str(file.estimated_rows)
    return response


def _detail(suggestion_ref):
    query, token, _ = _arguments(export=False, detail=True)
    public_ref(suggestion_ref)
    binding = resolve_read_snapshot(token)
    as_of = binding.as_of_time
    service = WorkbenchCalibrationService(g.db)
    with PLAN_READ_SLOTS.slot():
        with service.read_snapshot() as ledger_scope:
            detail = service.read_detail(
                ledger_scope,
                query,
                suggestion_ref,
                bind_snapshot=lambda content: rebind_read_snapshot(
                    query.scope(), content, token, binding=binding
                ),
            )
        # 读事务已释放：样本评估、报工明细和更正记录只在内存里用已读出的事实投影，仍占着读额度。
        data = suggestion_detail(detail, query, as_of=as_of)
    return query_success(data, detail["snapshot"], byte_limit=MAX_RESPONSE_BYTES, too_large_message=_TOO_LARGE)


@api_endpoint
def calibration_list():
    return _list()


@api_endpoint
def calibration_detail(suggestion_ref):
    return _detail(suggestion_ref)


@api_endpoint
def calibration_export():
    return _export()


def register_calibration_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calibration", view_func=calibration_list, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calibration/export", view_func=calibration_export, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/calibration/<suggestion_ref>", view_func=calibration_detail, methods=["GET"])
    register_calibration_table_routes(bp)
