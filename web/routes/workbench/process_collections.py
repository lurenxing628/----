"""Process collection mutations with exact preview selection and shared receipts."""

from flask import current_app, g

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_actions import normalize_process_part_create
from core.models.workbench_process_op_type_match import MATCH_OP_TYPES_ACTION, MATCH_OP_TYPES_OPERATION
from core.models.workbench_process_supplier_reassign import REASSIGN_ACTION, REASSIGN_OPERATION
from core.models.workbench_process_table_query import process_scope_request
from core.services.workbench.command_prefetch import revision_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import PROCESS_OP_TYPE_MATCH_CONFIRM_SOURCE_KEYS
from core.services.workbench.process.op_type_match import WorkbenchProcessOpTypeMatchService
from core.services.workbench.process.part_actions import WorkbenchProcessPartActionService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.process.supplier_reassign import WorkbenchProcessSupplierReassignService
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .process_action_context import action_preview, admit_preview, confirmed_body
from .process_json import process_command_body, read_process_json
from .request_params import current_snapshot_time
from .resource_action_context import read_endpoint

DELETE_COLUMNS = (
    ("business_code", "图号"),
    ("label", "零件名称"),
    ("route_raw", "原始路线"),
    ("route_parsed", "路线解析标记"),
    ("remark", "备注"),
    ("operation_count", "工序数量"),
    ("external_group_count", "外协组数量"),
)
REASSIGN_COLUMNS = (
    ("business_code", "图号"),
    ("label", "零件名称"),
    ("scope_kind", "范围"),
    ("op_type_label", "工种"),
    ("kept_days", "保持周期（天）"),
    ("new_supplier_default_days", "新供应商默认周期（天）"),
    ("result", "处理结果"),
    ("reason", "说明"),
)


@api_endpoint
def process_create():
    body = process_command_body(
        "新增零件",
        1024 * 1024,
        incomplete="提交的内容不完整或有多余项，零件还没有新增。请刷新页面后重新填写。",
    )
    domain = WorkbenchProcessPartActionService(g.db, current_app.logger)
    payload = normalize_process_part_create(body["input"])
    result = WorkbenchCommandService(g.db, current_app.logger).execute(
        action="process.create",
        guard=lambda: domain.prepare_create(payload),
        mutate=domain.apply_create,
    )
    return json_response(result)


@read_endpoint
def process_bulk_preview():
    body = read_process_json("删除预检", 4 * 1024 * 1024)
    if not keys_conform(body, ("refs", "scope")):
        raise WorkbenchCommandRejected(
            "invalid_input", "提交的内容不完整或有多余项，零件没有删除。请刷新页面后重新点「检查删除范围」。", 400
        )
    page_request = process_scope_request(body["scope"])
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    with reader.read_snapshot():
        preview = WorkbenchProcessPartActionService(g.db, current_app.logger).preview_delete(
            body["refs"], scope=page_request
        )
        result = action_preview(
            preview,
            "process_bulk.confirm",
            extra={"columns": [{"key": key, "label": label} for key, label in DELETE_COLUMNS]},
        )
    return query_success(result, as_of)


@api_endpoint
def process_bulk_confirm():
    body = confirmed_body({"preview_ref"})
    preview = admit_preview(body["input"]["preview_ref"], "part.bulk_delete")
    result = WorkbenchCommandService(g.db, current_app.logger).execute(
        action="process_bulk.confirm",
        guard=lambda: preview,
        mutate=lambda current_preview: WorkbenchProcessPartActionService(g.db, current_app.logger).confirm_delete(
            current_preview
        ),
    )
    return json_response(result)


@read_endpoint
def process_reassign_supplier_preview():
    body = read_process_json("批量改派供应商预检", 4 * 1024 * 1024)
    if not keys_conform(body, ("refs", "from_supplier_ref", "to_supplier_ref", "scope")):
        raise WorkbenchCommandRejected(
            "invalid_input", "提交的内容不完整或有多余项，供应商没有改派。请刷新页面后重新检查。", 400
        )
    page_request = process_scope_request(body["scope"])
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    with reader.read_snapshot():
        preview = WorkbenchProcessSupplierReassignService(g.db).preview_reassign(
            body["refs"],
            from_supplier_ref=body["from_supplier_ref"],
            to_supplier_ref=body["to_supplier_ref"],
            scope=page_request,
        )
        result = action_preview(
            preview,
            REASSIGN_ACTION,
            extra={"columns": [{"key": key, "label": label} for key, label in REASSIGN_COLUMNS]},
        )
    return query_success(result, as_of)


@api_endpoint
def process_reassign_supplier_confirm():
    body = confirmed_body({"preview_ref"})
    preview = admit_preview(body["input"]["preview_ref"], REASSIGN_OPERATION)
    result = WorkbenchCommandService(g.db, current_app.logger).execute(
        action=REASSIGN_ACTION,
        guard=lambda: preview,
        mutate=lambda current_preview: WorkbenchProcessSupplierReassignService(g.db).confirm_reassign(
            current_preview, now=wall_clock(current_app)()
        ),
    )
    return json_response(result)


@read_endpoint
def process_match_op_types_preview():
    body = read_process_json("批量匹配已登记工种预检", 4 * 1024 * 1024)
    if not keys_conform(body, ("refs", "scope")):
        raise WorkbenchCommandRejected(
            "invalid_input", "提交的内容不完整或有多余项，工种没有匹配。请刷新页面后重新检查。", 400
        )
    page_request = process_scope_request(body["scope"])
    as_of = current_snapshot_time()
    reader = WorkbenchProcessQueryService(g.db, current_app.logger)
    service = WorkbenchProcessOpTypeMatchService(g.db)
    with reader.read_snapshot() as scope:
        reads = service.read_preview(body["refs"], scope=page_request, read_scope=scope)
    return query_success(action_preview(service.plan_preview(reads), MATCH_OP_TYPES_ACTION), as_of)


@api_endpoint
def process_match_op_types_confirm():
    body = confirmed_body({"preview_ref"})
    preview = admit_preview(body["input"]["preview_ref"], MATCH_OP_TYPES_OPERATION)
    service = WorkbenchProcessOpTypeMatchService(g.db)

    def prefetch():
        with TransactionManager(g.db).transaction():
            reads = service.read_confirm(preview)
            stamp = revision_stamp(g.db, PROCESS_OP_TYPE_MATCH_CONFIRM_SOURCE_KEYS)
        return service.check_confirm(preview, reads), stamp

    result = WorkbenchCommandService(g.db, current_app.logger).execute_prefetched(
        action=MATCH_OP_TYPES_ACTION,
        prefetch=prefetch,
        confirm_in_lock=lambda _prepared: None,
        mutate=lambda checked: service.apply_confirm(*checked, now=wall_clock(current_app)()),
    )
    return json_response(result)


def register_process_collection_routes(bp):
    bp.add_url_rule("/api/workbench/v1/process/parts/create", view_func=process_create, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/process/parts/bulk-preview", view_func=process_bulk_preview, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/process/parts/bulk-confirm", view_func=process_bulk_confirm, methods=["POST"])
    bp.add_url_rule(
        "/api/workbench/v1/process/parts/reassign-supplier-preview",
        view_func=process_reassign_supplier_preview,
        methods=["POST"],
    )
    bp.add_url_rule(
        "/api/workbench/v1/process/parts/reassign-supplier-confirm",
        view_func=process_reassign_supplier_confirm,
        methods=["POST"],
    )
    bp.add_url_rule(
        "/api/workbench/v1/process/parts/match-op-types-preview",
        view_func=process_match_op_types_preview,
        methods=["POST"],
    )
    bp.add_url_rule(
        "/api/workbench/v1/process/parts/match-op-types-confirm",
        view_func=process_match_op_types_confirm,
        methods=["POST"],
    )
