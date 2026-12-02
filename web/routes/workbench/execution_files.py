"""Retained decoded report rows and read-only preflight; one atomic ledger command."""

from datetime import datetime
from io import BytesIO
from typing import Dict

from flask import current_app, g, request, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_field_report_file import ROW_LIMIT
from core.models.workbench_field_report_source import PreparedFieldReportSource
from core.services.workbench import messages
from core.services.workbench.execution.field_report_files import FieldReportFileService
from core.services.workbench.execution.field_report_files_codec import BYTE_LIMIT, MIME, decode_reports, encode_issues
from core.services.workbench.execution.field_workspace import FieldWorkspaceService
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.shared.key_sets import keys_conform
from core.shared.strict_json import load_strict_json
from web.api_responses import json_response, query_success
from web.routes.workbench.api_responses import api_endpoint
from web.routes.workbench.read_budget import PLAN_READ_SLOTS
from web.routes.workbench.read_context import (
    fact_value,
    rebind_read_facts,
    rebind_read_snapshot,
    resolve_read_snapshot,
)
from web.routes.workbench.request_json import read_upload_form, rejecter, single_value_arguments
from web.routes.workbench.resource_action_context import (
    admit_retained_context,
    read_endpoint,
    resolve_context,
    retain_context,
)
from web.routes.workbench.write_context import preview_write_context
from web.runtime_host import wall_clock

from .execution_request import field_command, field_read

# 报工文件弹窗：没有预检结果时按钮叫「开始预检」，出了预检结果后改为「重新预检」；换文件要点「选择文件」。
PREVIEW_NAMESPACE = 'workbench-field-file-preview-v1'


@read_endpoint
def field_file_preview():
    shape = '请先选择一个文件，并确认本页数据没有过期；报工还没有写入。请刷新页面后点「开始预检」。'
    form = read_upload_form({'scope', 'snapshot_ref'}, transport=shape, shape=shape)
    scope = normalize_scope(load_strict_json(form['scope'], on_malformed=rejecter(
        '文件导入范围读不出来，报工还没有写入。请刷新页面后重新点「开始预检」。')))
    token = form['snapshot_ref']
    if not token:
        raise WorkbenchCommandRejected('snapshot_required', messages.STALE, 400)
    # 读票先于解析工作簿：过期、伪造或别的范围签的票当场按数据已更新拒绝，上传的文件不做 XLSX 工作簿解析。
    # 筛选是稀疏的：显传的计划须与票上相同；省略时票上只许多出服务当时补入的计划，解析后仍核实际计划与实时事实。
    binding = resolve_read_snapshot(token)
    binding.require_scope_fields({'kind': 'field', **scope.filters}, allowed_extra=('plan_ref',))
    content = request.files['file'].read(BYTE_LIMIT + 1)
    # 文件先在读事务外解析，再在读快照内单次预分类并只读本文件实际待核对的目标任务范围。
    parsed_times: Dict[str, datetime] = {}
    decoded = decode_reports(content, parsed_times=parsed_times)
    source = PreparedFieldReportSource.build(decoded, parsed_times)
    files = FieldReportFileService(g.db, production=WorkbenchProductionReportService(g.db, clock=wall_clock(current_app)))
    reader = FieldWorkspaceService(g.db, ledger=files.production.ledger)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as ws_scope:
            read_state = reader.prepare_read(ws_scope, scope)
            read_facts = fact_value(read_state.state)
            snapshot = rebind_read_facts(
                {'kind': 'field', **read_state.scope.filters}, read_facts, token, binding=binding
            )
            classified = files.classify_source(source)
            cohort = reader.file_cohort(
                ws_scope,
                read_state,
                task_refs=classified.task_refs,
                blank_number_task_refs=classified.blank_number_task_refs,
            )
            preview, _ = files.prepare_classified(ws_scope.ledger_scope, classified, cohort)
    document = {
        'scope': read_state.scope,
        'read_state': read_facts,
        'can_confirm': preview['can_confirm'],
        'rows': preview['rows'],
    }
    ref, expiry = retain_context(PREVIEW_NAMESPACE, document, source, key=source.source_ref)
    context = preview_write_context(ref, expiry, ['import_confirm'])
    if not preview['can_confirm']:
        context.update(capabilities={'import_confirm': False}, blocked_reasons=[{'code': 'constraint_conflict', 'message': '文件里有问题行或没有可导入的记录，一条报工都没有写入。请修好文件后点「选择文件」重新选择，再点「开始预检」。'}])
    preview.update(preview_ref=ref, expires_at=expiry, write_context=context)
    return query_success(preview, snapshot)


@api_endpoint
def field_file_confirm():
    body = field_command()
    if not keys_conform(body['input'], ('preview_ref',)):
        raise WorkbenchCommandRejected('invalid_input', '只能确认刚才预检过的那份文件，报工还没有写入。请点「重新预检」。', 400)
    ref = body['input']['preview_ref']
    # Replay must remain possible after the retained source and edit tokens expire.
    service = WorkbenchProductionReportService(g.db, clock=wall_clock(current_app))
    files = FieldReportFileService(g.db, production=service)
    reader = FieldWorkspaceService(g.db, ledger=service.ledger)

    def admit_preview():
        # Step 0: resolve preview document/source once, verify write_token and confirmability before prefetch/lock.
        ticket = admit_retained_context(PREVIEW_NAMESPACE, ref, body['write_token'])
        document, _source = ticket.value
        if not document['can_confirm']:
            raise WorkbenchCommandRejected('stale_write', '预检结果已过期，报工还没有写入，也没有替换任何内容。请点「重新预检」。')
        return ticket

    def load_items(ws_scope, retained):
        document, source = retained
        read_state = reader.prepare_read(ws_scope, document['scope'])
        if fact_value(read_state.state) != document['read_state']:
            raise WorkbenchCommandRejected('stale_write', '预检之后报工记录有变化，报工还没有写入。请点「重新预检」。')
        classified = files.classify_source(source)
        cohort = reader.file_cohort(
            ws_scope,
            read_state,
            task_refs=classified.task_refs,
            blank_number_task_refs=classified.blank_number_task_refs,
        )
        checked, prepared = files.prepare_classified(ws_scope.ledger_scope, classified, cohort)
        if not checked['can_confirm']:
            raise WorkbenchCommandRejected('stale_write', '预检之后报工记录有变化，报工还没有写入。请点「重新预检」。')
        return prepared

    # 整份现场范围和文件复核在拿写锁前的读快照里做；写锁里库没变就直接沿用，只核对并写入报工。
    return json_response(service.execute_import(
        ref,
        request_key=body['request_key'],
        admit_preview=admit_preview,
        load_items=load_items,
        admission=PLAN_READ_SLOTS.slot,
        read_snapshot=reader.read_snapshot,
    ))


@read_endpoint
def field_file_errors():
    arguments = single_value_arguments({'preview_ref'}, required={'preview_ref'},
                                       message='预检结果已过期，没有开始下载。请点「重新预检」。')
    document, _ = resolve_context(PREVIEW_NAMESPACE, arguments['preview_ref'], 'snapshot_stale')
    content = encode_issues(document['rows'])
    return send_file(BytesIO(content), mimetype=MIME, as_attachment=True, download_name='报工导入问题.xlsx', max_age=0)


def download(template):
    args = field_read()
    token = args.get('snapshot_ref')
    if not token:
        raise WorkbenchCommandRejected('snapshot_required', messages.STALE, 400)
    reader = FieldWorkspaceService(g.db)
    with PLAN_READ_SLOTS.slot():
        with reader.read_snapshot() as ws_scope:
            read_state = reader.prepare_read(ws_scope, normalize_scope(args))
            snapshot = rebind_read_snapshot({'kind': 'field', **read_state.scope.filters}, read_state.state, token)
            cohort = reader.export_cohort(ws_scope, read_state, template=template, row_limit=ROW_LIMIT)
            resource_codes = reader.file_resource_codes(ws_scope, cohort) if cohort['tasks'] else {}
    # 读事务和读额度都已释放：XLSX 只用已读出的现场范围生成。
    content, count = FieldReportFileService.download(cohort, template, resource_codes=resource_codes)
    response = send_file(BytesIO(content), mimetype=MIME, as_attachment=True,
                         download_name='现场分次报工模板.xlsx' if template else '现场报工导出.xlsx', max_age=0)
    response.headers['X-Workbench-Row-Count'] = str(count)
    response.headers['X-Workbench-Snapshot-Ref'] = snapshot['snapshot_ref']
    return response


@read_endpoint
def field_file_template():
    return download(True)


@read_endpoint
def field_file_export():
    return download(False)


def register_execution_file_routes(bp):
    root = '/api/workbench/v1/execution/files/'
    for path, view, method in [('preview', field_file_preview, 'POST'), ('confirm', field_file_confirm, 'POST'),
                               ('template', field_file_template, 'POST'), ('export', field_file_export, 'POST'),
                               ('errors', field_file_errors, 'GET')]:
        bp.add_url_rule(root + path, view_func=view, methods=[method])
