"""Batch first-sheet files, using common contexts and the existing command bus."""

from io import BytesIO

from flask import current_app, g, request, send_file

from core.errors import ValidationError
from core.models.content import content_text
from core.models.workbench_batch import object_fields, public_ref
from core.models.workbench_batch_file import MAX_BYTES, MAX_ROWS, MIME
from core.models.workbench_batch_query import batch_scope, snapshot_scope
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.services.workbench.batch.file_codec import write_batch_file
from core.services.workbench.batch.files import WorkbenchBatchFileService
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.file_issues_csv import ImportIssue, import_issues_csv
from core.shared.strict_json import load_strict_json
from web.api_responses import json_response, query_success
from web.public_token_registry import resolve_public_token

from .api_responses import api_endpoint
from .batch_context import BODY, PREVIEW_SCOPE, STALE, admit_preview, load_preview, retry_message, save_preview
from .read_context import bind_read_snapshot, current_snapshot_time, fact_value, resolve_read_snapshot, unbound_snapshot
from .request_json import command_body, read_json_body, read_upload_file, rejecter, single_value_arguments
from .resource_action_context import ROW_NOT_IMPORTED, file_response, issues_query_ref
from .write_context import preview_write_context


def download(content, name, count):
    response = send_file(BytesIO(content), mimetype=MIME, as_attachment=True, download_name=name)
    response.headers["X-Workbench-Row-Count"] = str(count)
    return response


@api_endpoint
def batch_template():
    if request.args:
        raise WorkbenchCommandRejected(
            "invalid_input", "模板下载不需要其他条件，没有开始下载。请直接点「下载模板」。", 400
        )
    # 示例行移到了「填写说明」表，数据表只留表头，用户不用先删示例再填。
    return download(write_batch_file([]), "批次导入模板.xlsx", 0)


@api_endpoint
def batch_import_preview():
    if request.args or set(request.files) != {"file"} or len(request.files.getlist("file")) != 1:
        raise WorkbenchCommandRejected("invalid_input", "请先选择一个批次 XLSX 文件，再点「开始预检」。", 400)
    if set(request.form) != {"mode", "scope", "snapshot_ref"} or any(
        len(request.form.getlist(key)) != 1 for key in request.form
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "没有选好导入方式，或本页数据已过期，文件还没有导入。请刷新页面后重新选择文件。", 400
        )
    scope_invalid = rejecter("文件导入范围不对，文件还没有导入。请刷新页面后重新点「开始预检」。")
    values = load_strict_json(request.form["scope"], on_malformed=scope_invalid)
    query = None
    try:
        query = batch_scope(values)
    except WorkbenchCommandRejected:
        # 范围内容不合格与读不出来报同一句，保持现有界面提示。
        scope_invalid()
    upload = request.files["file"]
    if not upload.filename or not upload.filename.lower().endswith(".xlsx") or not request.form["snapshot_ref"]:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "批次文件必须是 XLSX，并且要在当前页面数据下导入；文件还没有导入。请刷新页面后重新选择文件。",
            400,
        )
    # 读票先于读文件：先验票面与范围，再做轻量来源修订指纹核对；过期、改过、范围不符或资料已变时当场按数据已更新拒绝，上传的文件一字不读。
    read_binding = resolve_read_snapshot(request.form["snapshot_ref"])
    if read_binding.scope != content_text(snapshot_scope(query)):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def verify_snapshot(fingerprint):
        if read_binding.fingerprint != fact_value(fingerprint):
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    verify_snapshot(reader.facts.current_fingerprint())
    content = read_upload_file("批次文件超过 10 MB 上限，请缩小或拆分文件后重新点「开始预检」。", limit=MAX_BYTES)
    mode = request.form["mode"]
    parsed = WorkbenchBatchFileService.read(content, mode)
    if mode in ("append", "overwrite"):
        snap_mode = "import_preview"
        snap_filter = WorkbenchBatchFileService.import_preview_filter(parsed, mode)
    else:
        snap_mode = "collection"
        snap_filter = None

    with reader.facts.detached_read_snapshot(bind=verify_snapshot, mode=snap_mode, query_filter=snap_filter) as scope:
        document = WorkbenchBatchFileService(g.db, current_app.logger).preview(scope, mode, parsed)
        fingerprint = scope.fingerprint()
    token, expires_at = save_preview("import_confirm", None, document, fingerprint, with_expiry=True)
    data = {**document, "preview_ref": token, "expires_at": expires_at, "write_context": None}
    if document["can_confirm"]:
        data["write_context"] = preview_write_context(token, expires_at, ["batch.import_confirm"])
    return query_success(data, unbound_snapshot(reader.as_of))


_ISSUES_EXPIRED = "预检结果已过期，问题清单没有下载。请重新预检后再点「下载问题清单」。"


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
        binding = resolve_public_token(PREVIEW_SCOPE, issues_query_ref(), message=_ISSUES_EXPIRED, field="preview_ref")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("snapshot_stale", _ISSUES_EXPIRED) from exc
    if binding["action"] != "import_confirm" or binding["ref"] is not None:
        raise WorkbenchCommandRejected("snapshot_stale", _ISSUES_EXPIRED)
    return file_response(import_issues_csv("批次", _iter_batch_issues(binding["input"]), locators=()))


@api_endpoint
def batch_import_confirm():
    body = command_body(BODY, stale=STALE)
    normalized = object_fields(body["input"], ("preview_ref",), ("preview_ref",))
    token = normalized["preview_ref"]
    if not isinstance(token, str) or not token:
        raise WorkbenchCommandRejected("invalid_input", retry_message("import_confirm", "预检结果编号缺失"), 400)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def guard(ticket):
        binding = ticket.confirm_live()
        scope = BatchFactScope(reader.facts, command=True, mode="import_apply")
        try:
            if binding["fingerprint"] != scope.fingerprint():
                raise WorkbenchCommandRejected("stale_write", retry_message("import_confirm", "预检之后批次资料有变化"))
            return scope, binding["input"]
        except BaseException:
            scope.clear()
            raise

    def mutate(checked):
        scope, document = checked
        try:
            return WorkbenchBatchFileService(g.db, current_app.logger).apply(scope, document)
        finally:
            scope.clear()

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            request_key=body["request_key"],
            action="batch.import_confirm",
            context_ref=token,
            normalized_input=normalized,
            admit_ticket=lambda: admit_preview(token, "import_confirm", None, body["write_token"]),
            guard=guard,
            mutate=mutate,
        )
    )


@api_endpoint
def batch_export_preview():
    body = object_fields(read_json_body(BODY), ("selection", "scope", "refs"), ("selection", "scope"))
    query = batch_scope(body["scope"])
    if body["selection"] not in ("selected", "filtered") or not query.get("snapshot_ref"):
        raise WorkbenchCommandRejected(
            "invalid_input",
            "请先选好导出当前筛选还是导出选中的批次，没有开始下载。数据已更新时请先点「刷新」，再点「下载批次清单」。",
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

    def bind(fp):
        bind_read_snapshot(snapshot_scope(query), fp, query["snapshot_ref"], as_of=reader.as_of)

    if is_selected:
        with reader.facts.detached_read_snapshot(bind=bind, mode="batch_refs", target_refs=tuple(refs)) as scope:
            for ref in refs:
                scope.resolve(ref)
            fingerprint = scope.fingerprint()
    else:
        # 当前筛选可以一批都没有（下载只有表头的清单）；超过一次导出的行数上限在读取/排序前当场拒绝，不签这张票。
        refs, fingerprint = reader.read_export_selection(query, max_rows=MAX_ROWS, bind=bind)
    token = save_preview("export", None, {"refs": refs}, fingerprint)
    return query_success(
        {"export_ref": token, "count": len(refs), "selection": body["selection"]}, unbound_snapshot(reader.as_of)
    )


@api_endpoint
def batch_export():
    arguments = single_value_arguments(
        {"export_ref"}, required={"export_ref"}, message="导出范围已过期，没有开始下载。请重新点「下载批次清单」。"
    )
    binding = load_preview(arguments["export_ref"], "export", None)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def verify_export_snapshot(fingerprint):
        if binding["fingerprint"] != fingerprint:
            raise WorkbenchCommandRejected(
                "snapshot_stale", "导出范围里的批次有变化，没有开始下载。请重新点「下载批次清单」。"
            )

    target_refs = tuple(binding["input"]["refs"])
    with reader.facts.detached_read_snapshot(
        bind=verify_export_snapshot,
        mode="batch_export",
        target_refs=target_refs,
    ) as scope:
        entities = reader.export_entities(scope, binding["input"]["refs"])
    content = WorkbenchBatchFileService.export(entities)
    return download(content, "批次清单.xlsx", len(entities))


def register_batch_file_routes(bp):
    base = "/api/workbench/v1/entities/batch"
    for suffix, function, method in (
        ("template", batch_template, "GET"),
        ("import-preview", batch_import_preview, "POST"),
        ("import-errors", batch_import_issues, "GET"),
        ("import-confirm", batch_import_confirm, "POST"),
        ("export-preview", batch_export_preview, "POST"),
        ("export", batch_export, "GET"),
    ):
        bp.add_url_rule(base + "/" + suffix, view_func=function, methods=[method])
