"""Retain exact process previews in PreviewRegistry; only confirmed commands write SQLite."""

from core.models.workbench_process_file import INSTRUCTIONS, public_columns
from core.models.workbench_resource_action import public_action_row
from core.shared.key_sets import keys_conform

from .process_json import process_command_body
from .request_json import rejecter
from .resource_action_context import EXPIRED_MESSAGE, admit_action_preview_record, retain_action_preview_record

# 工艺文件导入和零件批量删除出了预检结果后，弹窗里的预检按钮都改叫「重新预检」；这里的提示都在那之后出现。
PREVIEW_SCOPE = "workbench-process-action-preview-v1"
STAGE_PREVIEW_SCOPE = "workbench-process-stage-preview-v1"


def action_preview(preview, command, *, kind=None, extra=None):
    ref = retain_action_preview_record(PREVIEW_SCOPE, preview)
    body = preview.as_dict()
    rejected = bool(body["summary"]["rejected"])
    capabilities = {command: not rejected}
    blocked_reasons = (
        [
            {
                "action": command,
                "code": "constraint_conflict",
                "message": "预检里有不能保存的行，工艺资料没有改动。请修好标红的行后点「重新预检」。",
            }
        ]
        if rejected
        else []
    )
    rows = (
        [{**public_action_row(row), "route_summary": row.get("route_summary")} for row in body["rows"]]
        if kind is not None
        else [public_action_row(row) for row in body["rows"]]
    )
    result = {
        "preview_ref": ref,
        "operation": body["operation"],
        "summary": body["summary"],
        "rows": rows,
        "can_confirm": not rejected,
        "capabilities": capabilities,
        "blocked_reasons": blocked_reasons,
        "scope": body["request"]["scope"],
        "notices": body["notices"],
    }
    if kind is not None:
        result.update(kind=kind, columns=public_columns(kind), instructions=INSTRUCTIONS[kind])
        result.update({key: body["request"][key] for key in ("format", "mode")})
    if extra:
        result.update(extra)
    return result


PROCESS_INCOMPLETE = "提交的内容不完整或有多余项，工艺资料还没有保存。请刷新页面后重新填写。"
PROCESS_STALE = "本页数据已变化，工艺资料还没有保存。请点「刷新最新资料」后重新核对再保存。"


def confirmed_body(input_keys):
    """Confirm a process preview: the command envelope whose input holds exactly the entry's ``input_keys``."""
    body = process_command_body("工艺操作", 4 * 1024 * 1024, incomplete=PROCESS_INCOMPLETE)
    if not keys_conform(body["input"], input_keys):
        rejecter(PROCESS_INCOMPLETE)()
    return body


def admit_preview(ref, operation):
    return admit_action_preview_record(
        PREVIEW_SCOPE,
        ref,
        operation,
        stale_message=EXPIRED_MESSAGE,
        mismatch_message="预检结果和这次工艺操作对不上，工艺资料没有改动。请点「重新预检」。",
    )
