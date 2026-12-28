"""Retained decoded report rows and read-only preflight; one atomic ledger command.

The import preflight takes no page read ticket: its targets do not depend on the page's filters or version. It binds
the current official plan_ref (which may be None) and ``EXECUTION_SOURCE_KEYS`` revisions into the retained preflight,
and confirming checks that state again after replaying by the original request key. Both read the file's
targets and every fact checking its rows needs inside one short read snapshot and check the rows after it closes,
still inside the read slot; what the check itself turns out to need reads at that snapshot's write stamp. When the
database moved past it, confirming reads and checks again under ``execute_prefetched`` and the preflight under
``run_with_stamp_retry``; moved again, both return ``snapshot_stale``. The preflight checks the rows at the request's
one clock reading, the time its response reports; confirming at a clock reading each round takes inside its read
snapshot (``read_file_batch``)."""

from datetime import datetime
from io import BytesIO
from types import MappingProxyType
from typing import Dict

from flask import current_app, g, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import BYTE_LIMIT, ROW_LIMIT
from core.models.workbench_field_report_source import PreparedFieldReportSource
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.execution.field_file_cohort import FieldFileCohortService
from core.services.workbench.execution.field_report_files import ISSUE_LOCATORS, FieldReportFileService, report_issues
from core.services.workbench.execution.field_report_files_codec import MIME, decode_reports
from core.services.workbench.execution.field_workspace import FieldWorkspaceService
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.facts.file_issues_csv import import_issues_csv
from core.services.workbench.facts.source_revisions import (
    EXECUTION_SOURCE_KEYS,
    read_source_revisions,
)
from core.shared.strict_parse import parse_bounded_positive_int
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest
from web.routes.workbench.api_responses import api_endpoint
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.routes.workbench.request_json import (
    BodyTexts,
    preview_confirm_body,
    read_upload_file,
    read_upload_form,
    single_value_arguments,
)
from web.routes.workbench.request_params import current_snapshot_time
from web.routes.workbench.resource_action_context import file_response, read_endpoint
from web.routes.workbench.write_context import admit_preview, retain_preview
from web.runtime_host import wall_clock

from .execution_request import field_read

# 报工文件弹窗：没有预检结果时按钮叫「开始预检」，出了预检结果后改为「重新预检」；换文件要点「选择文件」。
PREVIEW_NAMESPACE = "workbench-field-file-preview-v1"
_CONFIRM_UNREADABLE = "提交的内容格式不正确，请刷新页面后重新填写。"
_CONFIRM_BODY = BodyTexts(
    transport=_CONFIRM_UNREADABLE,
    malformed=_CONFIRM_UNREADABLE,
    incomplete="提交的内容不完整或有多余项，请刷新页面后重新填写。",
)
_PREVIEW_STALE = "预检结果已过期，请点「重新预检」。"


def _import_state(reader, ws_scope) -> str:
    """导入预检绑定的状态摘要：无筛选当前正式计划编号（可空）与现场来源修订。"""
    current_plan = reader.ledger.current_plan(ws_scope.ledger_scope)
    return preview_digest(
        {
            "plan_ref": current_plan["plan_ref"] if current_plan is not None else None,
            "revisions": read_source_revisions(reader.conn, EXECUTION_SOURCE_KEYS),
        }
    )


def _classify_and_targets(files, cohorts, ws_scope, source):
    """读快照内共用的单次源行预分类与目标任务读取。"""
    classified = files.classify_source(source)
    targets = cohorts.targets(ws_scope.ledger_scope, task_refs=classified.task_refs)
    return classified, targets


@read_endpoint
def field_file_preview():
    shape = "请先选择一个文件，再点「开始预检」。"
    read_upload_form(set(), transport=shape, shape=shape)
    content = read_upload_file("报工文件超过 8 MB 上限，请缩小或拆分文件后重新点「开始预检」。", limit=BYTE_LIMIT)
    # 文件先在读事务外解析，再在读快照内单次预分类、只读本文件实际待核对的目标任务与核对要读的事实，读快照结束后再核对。
    parsed_times: Dict[str, datetime] = {}
    decoded = decode_reports(content, parsed_times=parsed_times)
    source = PreparedFieldReportSource.build(decoded, parsed_times)
    as_of = current_snapshot_time()
    files = FieldReportFileService(g.db, production=WorkbenchProductionReportService(g.db, clock=lambda: as_of))
    reader = FieldWorkspaceService(g.db, ledger=files.production.ledger)
    cohorts = FieldFileCohortService(reader.ledger)

    def preview_once():
        with reader.read_snapshot() as ws_scope:
            read_facts = _import_state(reader, ws_scope)
            classified, targets = _classify_and_targets(files, cohorts, ws_scope, source)
            reads = files.read_preview(ws_scope.ledger_scope, classified, targets)
        return read_facts, classified, files.check_preview(reads)

    with PLAN_READ_SLOTS.slot():
        read_facts, classified, preview = run_with_stamp_retry(preview_once)
    document = {
        "read_state": read_facts,
        "can_confirm": preview["can_confirm"],
        "issues": report_issues(classified.rows),
    }
    ref = retain_preview(
        PREVIEW_NAMESPACE,
        target_identity=source.source_ref,
        normalized_input=(MappingProxyType(document), source),
        preview_output_digest=read_facts,
    )
    if preview["can_confirm"]:
        capabilities = {"import_confirm": True}
        blocked_reasons = []
    else:
        reason = (
            "文件存在未通过检查的行，请修正后重新选择并预检。"
            if preview["summary"]["rejected"] > 0
            else "文件里没有可导入的实际记录，请填写后重新选择并预检。"
        )
        capabilities = {"import_confirm": False}
        blocked_reasons = [{"code": "constraint_conflict", "message": reason}]
    preview.update(preview_ref=ref, capabilities=capabilities, blocked_reasons=blocked_reasons)
    return query_success(preview, as_of)


@api_endpoint
def field_file_confirm():
    body = preview_confirm_body(
        _CONFIRM_BODY,
        stale_ref=_PREVIEW_STALE,
        mismatch="只能确认刚才预检过的那份文件，请点「重新预检」。",
    )
    ref = body["input"]["preview_ref"]
    record = admit_preview(PREVIEW_NAMESPACE, ref, stale_message=_PREVIEW_STALE)
    document, _source = record.normalized_input
    if not document["can_confirm"]:
        raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
    service = WorkbenchProductionReportService(g.db, clock=wall_clock(current_app))
    files = FieldReportFileService(g.db, production=service)
    reader = FieldWorkspaceService(g.db, ledger=service.ledger)
    cohorts = FieldFileCohortService(service.ledger)

    def read_items(ws_scope, retained):
        retained_document, source = retained
        if _import_state(reader, ws_scope) != retained_document["read_state"]:
            raise WorkbenchCommandRejected("stale_write", "预检之后报工记录有变化，请点「重新预检」。")
        classified, targets = _classify_and_targets(files, cohorts, ws_scope, source)
        return files.read_confirm(ws_scope.ledger_scope, classified, targets)

    # 整份现场范围与文件行在拿写锁前的读快照里读齐，读快照结束后再复核；写锁里库没变就直接写入报工。
    return json_response(
        service.execute_import(
            ref,
            request_key=body["request_key"],
            retained=record.normalized_input,
            confirm_live=lambda: admit_preview(PREVIEW_NAMESPACE, ref, stale_message=_PREVIEW_STALE),
            read_items=read_items,
            prepare_items=files.check_confirm,
            admission=PLAN_READ_SLOTS.slot,
            read_snapshot=reader.read_snapshot,
        )
    )


@read_endpoint
def field_file_errors():
    arguments = single_value_arguments({"preview_ref"}, required={"preview_ref"}, message=_PREVIEW_STALE)
    try:
        record = admit_preview(PREVIEW_NAMESPACE, arguments["preview_ref"], stale_message=_PREVIEW_STALE)
    except WorkbenchCommandRejected as exc:
        raise WorkbenchCommandRejected("snapshot_stale", _PREVIEW_STALE) from exc
    document, _ = record.normalized_input
    return file_response(import_issues_csv("报工", document["issues"], locators=ISSUE_LOCATORS))


def download(template):
    args = field_read()
    as_of = current_snapshot_time()
    as_of_text = as_of.isoformat(timespec="seconds")
    scope_args = dict(args)
    new_rows_per_operation = 1
    if template:
        parsed_new_rows = parse_bounded_positive_int(
            scope_args.pop("new_rows_per_operation", 1),
            max_value=20,
            allow_str=False,
        )
        if parsed_new_rows is None:
            raise WorkbenchCommandRejected("invalid_input", "每道未完工工序预留新行数须为 1 到 20 的整数。", 400)
        new_rows_per_operation = parsed_new_rows
    reader = FieldWorkspaceService(g.db)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as ws_scope:
            read_state = reader.prepare_read(ws_scope, normalize_scope(scope_args))
            cohort = reader.export_cohort(
                ws_scope,
                read_state,
                template=template,
                row_limit=ROW_LIMIT,
                new_rows_per_operation=new_rows_per_operation,
            )
            resource_codes = reader.file_resource_codes(ws_scope, cohort) if cohort["tasks"] else {}
    # 读事务和读额度都已释放：XLSX 只用已读出的现场范围生成。
    content, count = FieldReportFileService.download(cohort, template, resource_codes=resource_codes)
    response = send_file(
        BytesIO(content),
        mimetype=MIME,
        as_attachment=True,
        download_name="现场分次报工模板.xlsx" if template else "现场报工导出.xlsx",
        max_age=0,
    )
    response.headers["X-Workbench-Row-Count"] = str(count)
    response.headers["X-Workbench-As-Of"] = as_of_text
    return response


@read_endpoint
def field_file_template():
    return download(True)


@read_endpoint
def field_file_export():
    return download(False)


def register_execution_file_routes(bp):
    root = "/api/workbench/v1/execution/files/"
    for path, view, method in [
        ("preview", field_file_preview, "POST"),
        ("confirm", field_file_confirm, "POST"),
        ("template", field_file_template, "POST"),
        ("export", field_file_export, "POST"),
        ("errors", field_file_errors, "GET"),
    ]:
        bp.add_url_rule(root + path, view_func=view, methods=[method])
