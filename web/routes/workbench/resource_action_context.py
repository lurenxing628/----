"""Server-owned action/export values held directly by public token bindings."""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import cast

from core.errors import ValidationError
from core.models.workbench_action_values import UPSERT_IMPORT_MODES
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import public_action_row, resource_scope_request, wire_resource_scope
from core.models.workbench_resource_file import instructions_for, public_columns
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_table_catalog import table_descriptor
from core.models.workbench_table_descriptor import FILE_FORMATS
from core.services.workbench.facts.file_issues_csv import ImportIssue, import_issues_csv
from core.shared.key_sets import keys_conform
from web.public_token_registry import issue_public_token_with_expiry, resolve_public_token

from .api_responses import worded_read_endpoint
from .request_json import (
    BodyTexts,
    opaque_ref,
    read_json_body,
    read_upload_file,
    read_upload_form,
    rejecter,
    single_value_arguments,
)
from .write_context import (
    AdmittedPreviewToken,
    preview_write_context,
    retain_action_preview,
    validate_preview_confirmation,
)

PREVIEW_SCOPE = "workbench-resource-preview-v1"
EXPORT_SCOPE = "workbench-resource-export-v1"
EXPIRED_MESSAGE = "预检结果已过期，请重新预检。"
IMPORT_MISMATCH_MESSAGE = "预检结果和这次操作对不上，数据没有改动。请点「重新预检」。"
STALE_REF_MESSAGE = "这次操作的编号已失效，数据没有改动。请关掉弹窗后重新打开。"
CONFIRM_MISMATCH_MESSAGE = "只能确认刚才预检过的那一批，数据没有改动。请点「重新预检」。"
PAGE_STALE_MESSAGE = "本页数据已过期，数据没有改动。请刷新页面后重新填写。"
# Duplicate keys share the syntax-error text rather than silently taking the last scope or ref.
BODY = BodyTexts(
    transport="提交的内容格式不正确，数据没有改动。请刷新页面后重新填写。",
    malformed="提交的内容格式不正确或有重复项，数据没有改动。请刷新页面后重新填写。",
    incomplete="提交的内容不完整或有多余项，数据没有改动。请刷新页面后重新填写。",
)


@dataclass(frozen=True)
class RetainedContext:
    document: object
    content: object


read_endpoint = worded_read_endpoint(
    "资源预检或下载没有完成，数据没有改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。"
)


def json_body(required, optional=()):
    body = read_json_body(BODY)
    if not keys_conform(body, required, optional):
        rejecter(BODY.incomplete)()
    return body


def scope_input(kind, body):
    """The viewed list's validated request, its read-binding scope and snapshot token."""
    request = resource_scope_request(kind, body["scope"], size=body.get("page_size", 20))
    return request, request.scope(), opaque_ref(body["snapshot_ref"], STALE_REF_MESSAGE)


def export_identity(arguments):
    """The JSON view of export arguments: the request's wire scope plus any explicit refs."""
    return {
        **{key: value for key, value in arguments.items() if key != "request"},
        "scope": wire_resource_scope(arguments["request"]),
    }


def retain_context(namespace, document, content, *, key):
    """Retain an export or field-report document, read-only, with its read binding or parsed source."""
    token, expiry = issue_public_token_with_expiry(
        namespace, RetainedContext(MappingProxyType(document), content), key=key, ttl_seconds=900
    )
    return token, datetime.fromtimestamp(expiry).isoformat(timespec="seconds")


def resolve_context(namespace, ref, code, *, expired_message=EXPIRED_MESSAGE):
    try:
        value = resolve_public_token(
            namespace, ref, message="预检结果已过期，数据没有改动。请重新预检。", field="preview_ref"
        )
    except ValidationError as exc:
        raise WorkbenchCommandRejected(code, expired_message) from exc
    return value.document, value.content


def retain_export(kind, document, read_binding, *, key):
    """Retain a resource, relation or calendar export: the three share ``EXPORT_SCOPE``, so the document and its
    reuse key both lead with ``kind``, the family ``resolve_export`` checks before any family field is read.
    ``read_binding`` is the list snapshot the preview checked; a calendar export retains ``None`` and resolves its
    own read snapshot when downloaded."""
    return retain_context(EXPORT_SCOPE, {"kind": kind, **document}, read_binding, key=(kind,) + key)


def resolve_export(ref, kind):
    """The export document and read binding ``ref`` retained, refused as stale when it was issued for another kind."""
    document, read_binding = resolve_context(EXPORT_SCOPE, ref, "snapshot_stale")
    if document["kind"] != kind:
        raise WorkbenchCommandRejected(
            "snapshot_stale", "这次导出的编号属于另一类记录，没有开始下载。请刷新页面后重新点「导出」。"
        )
    return document, read_binding


def admit_retained_context(namespace, ref, write_token) -> AdmittedPreviewToken:
    """Step 0 retained-context admission: resolve once and validate write_token before prefetch or write lock."""
    document, content = resolve_context(namespace, ref, "stale_write")
    validate_preview_confirmation(write_token, ref)
    return AdmittedPreviewToken(namespace, ref, (document, content), EXPIRED_MESSAGE)


def issue_preview(kind, preview):
    ref, expires_at = retain_action_preview(PREVIEW_SCOPE, preview)
    body = preview.as_dict()
    action = body["operation"]
    context = preview_write_context(ref, expires_at, [action])
    rejected = body["summary"]["rejected"] != 0
    if rejected:
        context["capabilities"][action] = False
        context["blocked_reasons"] = [
            {
                "action": action,
                "code": "constraint_conflict",
                "message": "这一批里有不能提交的行，数据没有改动。请修好标红的行后重新预检。",
            }
        ]
    result = {
        "preview_ref": ref,
        "expires_at": expires_at,
        "operation": action,
        "summary": body["summary"],
        "rows": [public_action_row(row) for row in body["rows"]],
        "can_confirm": not rejected,
        "write_context": context,
        "columns": public_columns(kind),
    }
    if action.endswith(".import"):
        result.update({key: body["request"][key] for key in ("actual_source_ref", "format", "mode")})
        category = body["request"]["category"] if kind == "op_type" else None
        result["instructions"] = instructions_for(kind, category)
        if kind == "op_type":
            result["category"] = category
    else:
        result["scope"] = body["request"]["scope"]
    return result


def issue_file_preview(preview, *, columns, instructions):
    """导入预检的公开响应。关联资料与日历文件家族共用；资源家族的 issue_preview 还要兼顾批量删除，不并进来。"""
    ref, expires_at = retain_action_preview(PREVIEW_SCOPE, preview)
    body = preview.as_dict()
    action = body["operation"]
    context = preview_write_context(ref, expires_at, [action])
    rejected = body["summary"]["rejected"] != 0
    if rejected:
        context["capabilities"][action] = False
        context["blocked_reasons"] = [
            {
                "action": action,
                "code": "constraint_conflict",
                "message": "这一批里有不能提交的行，数据没有改动。请修好标红的行后重新预检。",
            }
        ]
    return {
        "preview_ref": ref,
        "expires_at": expires_at,
        "operation": action,
        "summary": body["summary"],
        "rows": [public_action_row(row) for row in body["rows"]],
        "can_confirm": not rejected,
        "write_context": context,
        "columns": columns,
        "scope": body["request"]["scope"],
        "actual_source_ref": body["request"]["actual_source_ref"],
        "format": body["request"]["format"],
        "mode": body["request"]["mode"],
        "instructions": instructions,
    }


def upload_body():
    """导入预检的 multipart 请求：恰好一个文件，外加格式与导入方式，多一项少一项都拒绝。"""
    shape = "请上传一个文件并选好格式和导入方式；数据没有改动。选好后点「开始预检」。"
    form = read_upload_form({"format", "mode"}, transport=shape, shape=shape)
    fmt, mode = form["format"], form["mode"]
    if fmt not in FILE_FORMATS or mode not in UPSERT_IMPORT_MODES:
        raise WorkbenchCommandRejected(
            "invalid_input", "只支持 CSV 或 XLSX 按编号增量导入；数据没有改动。请换用正确的文件后点「开始预检」。", 400
        )
    content = read_upload_file("文件超过允许的大小，请缩小文件后重新选择，再点「开始预检」。")
    return content, fmt, mode


def admit_export_selection(body, *, explicit_value="selected", message):
    selection = body["selection"]
    if selection not in ("all", "filtered", explicit_value) or ("refs" in body) != (selection == explicit_value):
        raise WorkbenchCommandRejected("invalid_input", message, 400)
    return selection


def download_query(required):
    """A download's query string: exactly the required keys, each given once."""
    return single_value_arguments(
        required, required=required, message="下载条件不完整或有多余项，没有开始下载。请刷新页面后重新点「导出」。"
    )


def download_args(required):
    fmt = download_query(required)["format"]
    if fmt not in FILE_FORMATS:
        raise WorkbenchCommandRejected(
            "invalid_input", "下载只支持 CSV 或 XLSX 格式，没有开始下载。请重新选择格式后点「导出」。", 400
        )
    return fmt


def file_response(download):
    from io import BytesIO

    from flask import send_file

    response = send_file(
        BytesIO(download.content),
        mimetype=download.mime_type,
        as_attachment=True,
        download_name=download.filename,
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Workbench-Row-Count"] = str(download.row_count)
    return response


ROW_NOT_IMPORTED = "这一行没有导入"
_ISSUES_QUERY = "下载条件不完整或有多余项，问题清单没有下载。请重新预检后再点「下载问题清单」。"
_ISSUES_EXPIRED = "预检结果已过期，问题清单没有下载。"
_REFRESH_EXPIRED = "预检结果已过期，数据没有改动。请点「更换文件」重新选择文件后预检。"
_PRUNE_EXPIRED = "预检结果已过期，报错行没有剔除，数据没有改动。请点「更换文件」重新选择文件后预检。"
_PRUNE_EMPTY = "去掉报错的行以后没有可保留的有效行，数据没有改动。请改好文件后点「更换文件」重新选择。"


def issues_query_ref():
    """问题清单下载的查询串：恰好一个 ``preview_ref``。"""
    arguments = single_value_arguments({"preview_ref"}, required={"preview_ref"}, message=_ISSUES_QUERY)
    return opaque_ref(arguments["preview_ref"], STALE_REF_MESSAGE)


def _retained_import(namespace, operation, ref, expired_message):
    """这张表一份还在有效期内的导入预检。同一保存区还放着别的表和批量删除的预检，编号属于别的操作同样按过期拒绝。"""
    try:
        preview = resolve_public_token(namespace, ref, message=expired_message, field="preview_ref")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("snapshot_stale", expired_message) from exc
    if preview.as_dict()["operation"] != operation:
        raise WorkbenchCommandRejected("snapshot_stale", expired_message)
    return preview


_DIAGNOSTIC_SEVERITY = {"error": "错误", "warning": "警告"}


def _iter_import_issues(rows, labels, *, include_route_diagnostics: bool):
    """逐条产出问题项供 CSV 编码器单遍消费：路线无效行从 route_summary.diagnostics 输出工序号、严重度与说明，与页面同源。"""
    for row in rows:
        for error in row["errors"]:
            column = labels.get(error["field"])
            if include_route_diagnostics and error["code"] == "route_invalid":
                for diagnostic in row["route_summary"]["diagnostics"]:
                    yield ImportIssue(
                        row["row"],
                        row["business_code"],
                        ROW_NOT_IMPORTED,
                        diagnostic["message"],
                        ((column, diagnostic.get("sequence"), _DIAGNOSTIC_SEVERITY[diagnostic["severity"]]),),
                    )
            elif include_route_diagnostics:
                yield ImportIssue(
                    row["row"],
                    row["business_code"],
                    ROW_NOT_IMPORTED,
                    error["message"],
                    ((column, None, _DIAGNOSTIC_SEVERITY["error"]),),
                )
            else:
                yield ImportIssue(row["row"], row["business_code"], ROW_NOT_IMPORTED, error["message"], ((column,),))


def import_issues_response(namespace, operation, table_id):
    """``GET …/import-errors?preview_ref=``：10 张保留预检表共用的问题清单下载。

    每个行错误写一行，定位列“出错的列”写那一列在文件里的表头；不落在某一列上的问题这一格留空（与预检表格里
    显示“数据”同一口径）。工艺路线表另带“工序号、严重度”两列，路线无效行直接从 ``route_summary.diagnostics``
    输出逐条诊断。没有问题项时文件只有表头，界面只在这份预检有问题项时给下载。"""
    preview = _retained_import(namespace, operation, issues_query_ref(), _ISSUES_EXPIRED)
    descriptor = table_descriptor(table_id)
    labels = {column["key"]: column["label"] for column in descriptor["columns"]}
    is_route = table_id == "route"
    locators = ("出错的列", "工序号", "严重度") if is_route else ("出错的列",)
    issues = _iter_import_issues(preview.as_dict()["rows"], labels, include_route_diagnostics=is_route)
    return file_response(import_issues_csv(descriptor["file_stem"], issues, locators=locators))


def retained_import_preview(namespace, operation, rerun):
    """``POST …/preview-retained {preview_ref, action}``：8 张独立主数据表共用的保留源动作入口。

    ``action`` 仅接受 ``"refresh"`` 或 ``"prune"``：
    - ``"refresh"``：按当前保留源原样重跑预检（绝不自动剔除新出现的报错行）；
    - ``"prune"``：仅按服务端该票记录的错误行调用 ``without_rows`` 后重跑预检，剩 0 行拒绝（422）。"""
    body = json_body({"preview_ref", "action"})
    action = body["action"]
    if action not in ("refresh", "prune"):
        rejecter(BODY.incomplete)()
    ref = opaque_ref(body["preview_ref"], STALE_REF_MESSAGE)
    expired = _REFRESH_EXPIRED if action == "refresh" else _PRUNE_EXPIRED
    preview = _retained_import(namespace, operation, ref, expired)
    # 保留的导入预检都带着读文件时交出的保留源。
    source = cast(PreparedImportSource, preview.source)
    if action == "refresh":
        return rerun(source)
    kept = source.without_rows({row["row"] for row in preview.as_dict()["rows"] if row["errors"]})
    if not kept.parsed()[0]:
        raise WorkbenchCommandRejected("invalid_input", _PRUNE_EMPTY, 422)
    return rerun(kept)
