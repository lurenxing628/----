"""Batch first-sheet files, using common contexts and the existing command bus."""

from io import BytesIO

from flask import current_app, g, request, send_file

from core.models.workbench_batch import object_fields, public_ref
from core.models.workbench_batch_file import MAX_BYTES, MAX_ROWS, MIME
from core.models.workbench_batch_query import batch_scope
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.file_codec import write_batch_file
from core.services.workbench.batch.files import WorkbenchBatchFileService
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_issues_csv import ImportIssue, import_issues_csv
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest

from .api_responses import api_endpoint
from .batch_context import BODY, PREVIEW_SCOPE, load_preview, retry_message, save_preview
from .request_json import command_body, read_json_body, read_upload_file
from .request_params import current_snapshot_time
from .resource_action_context import ROW_NOT_IMPORTED, file_response, issues_query_ref
from .write_context import admit_preview


def download(content, name, count, *, as_of=None):
    response = send_file(BytesIO(content), mimetype=MIME, as_attachment=True, download_name=name)
    response.headers["X-Workbench-Row-Count"] = str(count)
    if as_of is not None:
        response.headers["X-Workbench-As-Of"] = as_of if isinstance(as_of, str) else as_of.isoformat(timespec="seconds")
    return response


@api_endpoint
def batch_template():
    if request.args:
        raise WorkbenchCommandRejected(
            "invalid_input", "模板下载不需要其他条件，没有开始下载。请直接点「下载模板」。", 400
        )
    # 示例行移到了「填写说明」表，数据表只留表头，用户不用先删示例再填。
    return download(write_batch_file([]), "批次导入模板.xlsx", 0)


def _import_target_identity(scope, mode, document):
    facts = scope.load()
    active_revs = {
        item["ref"]: item["revision"]
        for item in facts["WorkbenchEntityRefs"]
        if item["active"] and item["kind"] == "batch"
    }
    refs = sorted(
        {row["entity_ref"] for row in document["rows"] + document["deleted"] if row["entity_ref"] is not None}
    )
    return ("batch_import", mode, tuple((ref, active_revs.get(ref)) for ref in refs))


@api_endpoint
def batch_import_preview():
    if request.args or set(request.files) != {"file"} or len(request.files.getlist("file")) != 1:
        raise WorkbenchCommandRejected("invalid_input", "请先选择一个批次 XLSX 文件，再点「开始预检」。", 400)
    if set(request.form) != {"mode"} or len(request.form.getlist("mode")) != 1:
        raise WorkbenchCommandRejected(
            "invalid_input", "没有选好导入方式，文件还没有导入。请刷新页面后重新选择文件。", 400
        )
    upload = request.files["file"]
    if not upload.filename or not upload.filename.lower().endswith(".xlsx"):
        raise WorkbenchCommandRejected(
            "invalid_input",
            "批次文件必须是 XLSX，文件还没有导入。请重新选择文件。",
            400,
        )
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    content = read_upload_file("批次文件超过 10 MB 上限，请缩小或拆分文件后重新点「开始预检」。", limit=MAX_BYTES)
    mode = request.form["mode"]
    parsed = WorkbenchBatchFileService.read(content, mode)
    if mode in ("append", "overwrite"):
        snap_mode = "import_preview"
        snap_filter = WorkbenchBatchFileService.import_preview_filter(parsed, mode)
    else:
        snap_mode = "collection"
        snap_filter = None

    with reader.facts.detached_read_snapshot(mode=snap_mode, query_filter=snap_filter) as scope:
        document = WorkbenchBatchFileService(g.db, current_app.logger).preview(scope, mode, parsed)
        target_identity = _import_target_identity(scope, mode, document)
    token = save_preview(
        "import_confirm",
        None,
        {"mode": mode, "parsed": parsed, "document": document},
        target_identity=target_identity,
        preview_output=document,
    )
    data = {
        **document,
        "preview_ref": token,
        "capabilities": {"batch.import_confirm": bool(document["can_confirm"])},
        "blocked_reasons": [],
    }
    return query_success(data, reader.as_of)


_ISSUES_EXPIRED = "预检结果已失效，问题清单没有下载。请重新预检后再点「下载问题清单」。"


def _iter_batch_issues(document):
    for row in document["rows"]:
        for message in row["errors"]:
            yield ImportIssue(row["row"], row["business_code"], ROW_NOT_IMPORTED, message, ())
    for item in document["deleted"]:
        for message in item["errors"]:
            yield ImportIssue(None, item["before"]["business_code"], "整份没有导入", message, ())


@api_endpoint
def batch_import_issues():
    """这份批次导入预检的问题清单：每个行错误写一行；整批替换时库里待删却删不了的批次写批次号、行号留空。"""
    try:
        record = admit_preview(
            PREVIEW_SCOPE, issues_query_ref(), stale_message=_ISSUES_EXPIRED, mismatch_message=_ISSUES_EXPIRED
        )
    except WorkbenchCommandRejected as exc:
        raise WorkbenchCommandRejected("snapshot_stale", _ISSUES_EXPIRED) from exc
    binding = record.normalized_input
    if binding["action"] != "import_confirm" or binding["ref"] is not None:
        raise WorkbenchCommandRejected("snapshot_stale", _ISSUES_EXPIRED)
    return file_response(import_issues_csv("批次", _iter_batch_issues(binding["input"]["document"]), locators=()))


@api_endpoint
def batch_import_confirm():
    body = command_body(BODY)
    normalized = object_fields(body["input"], ("preview_ref",), ("preview_ref",))
    token = normalized["preview_ref"]
    if not isinstance(token, str) or not token:
        raise WorkbenchCommandRejected("invalid_input", retry_message("import_confirm", "预检结果编号缺失"), 400)
    record = load_preview(token, "import_confirm", None)
    retained = record.normalized_input["input"]
    mode = retained["mode"]
    parsed = retained["parsed"]
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    if mode in ("append", "overwrite"):
        snap_mode = "import_preview"
        snap_filter = WorkbenchBatchFileService.import_preview_filter(parsed, mode)
    else:
        snap_mode = "collection"
        snap_filter = None

    def guard():
        preview_scope = BatchFactScope(reader.facts, command=True, mode=snap_mode, query_filter=snap_filter)
        try:
            current_document = WorkbenchBatchFileService(g.db, current_app.logger).preview(preview_scope, mode, parsed)
            current_identity = _import_target_identity(preview_scope, mode, current_document)
        finally:
            preview_scope.clear()
        if (
            not current_document["can_confirm"]
            or current_identity != record.target_identity
            or preview_digest(current_document) != record.preview_output_digest
        ):
            raise WorkbenchCommandRejected("stale_write", retry_message("import_confirm", "预检之后批次资料有变化"))
        return BatchFactScope(reader.facts, command=True, mode="import_apply"), current_document

    def mutate(checked):
        scope, document = checked
        try:
            return WorkbenchBatchFileService(g.db, current_app.logger).apply(scope, document)
        finally:
            scope.clear()

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            action="batch.import_confirm",
            guard=guard,
            mutate=mutate,
        )
    )


@api_endpoint
def batch_export():
    body = object_fields(read_json_body(BODY), ("selection", "scope", "refs"), ("selection", "scope"))
    query = batch_scope(body["scope"])
    if body["selection"] not in ("selected", "filtered"):
        raise WorkbenchCommandRejected(
            "invalid_input",
            "请先选好导出当前筛选还是导出选中的批次，没有开始下载。请重新选择后点「下载批次清单」。",
            400,
        )
    is_selected = body["selection"] == "selected"
    if is_selected:
        refs = body.get("refs")
        if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_ROWS:
            raise WorkbenchCommandRejected(
                "invalid_input",
                "导出要选 1 至 5000 个批次且不能重复，没有开始下载。请重新选择后点「下载批次清单」。",
                400,
            )
        refs = [public_ref(ref) for ref in refs]
        if len(set(refs)) != len(refs):
            raise WorkbenchCommandRejected(
                "invalid_input", "选中的批次有重复，没有开始下载。请重新选择后点「下载批次清单」。", 400
            )
    elif "refs" in body:
        raise WorkbenchCommandRejected(
            "invalid_input", "导出当前筛选时不能再带选中的批次，没有开始下载。请重新选择后点「下载批次清单」。", 400
        )
    else:
        refs = []
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    if is_selected:
        with reader.facts.detached_read_snapshot(mode="batch_export", target_refs=tuple(refs)) as scope:
            entities = reader.export_entities(scope, refs)
    else:
        entities = reader.export_filtered_entities(query, max_rows=MAX_ROWS)
    content = WorkbenchBatchFileService.export(entities)
    return download(content, "批次清单.xlsx", len(entities), as_of=reader.as_of)


def register_batch_file_routes(bp):
    base = "/api/workbench/v1/entities/batch"
    for suffix, function, method in (
        ("template", batch_template, "GET"),
        ("import-preview", batch_import_preview, "POST"),
        ("import-errors", batch_import_issues, "GET"),
        ("import-confirm", batch_import_confirm, "POST"),
        ("export", batch_export, "POST"),
    ):
        bp.add_url_rule(base + "/" + suffix, view_func=function, methods=[method])
