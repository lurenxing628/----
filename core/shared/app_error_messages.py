"""AppError 给用户看的文案：内部英文、机器键名与路径不外露，校验错误换成字段中文叫法；HTTP 错误处理与排产失败回执共用。"""

from __future__ import annotations

import re
from typing import Optional

from core.errors import AppError, ErrorCode, error_response
from core.shared.field_labels import user_field_label

_INTERNAL_ASCII_RE = re.compile(r"[A-Za-z]")
_MACHINE_FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_PATH_LIKE_RE = re.compile(r"(^|[\s:：,，;；(（\[{])(/[A-Za-z0-9_.-]|[A-Za-z]:[\\/]|\\\\|\.{1,2}/)")
_PUBLIC_LITERAL_MESSAGE_FIELDS = {"version"}
_SYSTEM_INTERNAL_FIELDS = frozenset({"expected_state_revision", "idempotency_key", "plan_context", "plan_identity"})
_SYSTEM_INTERNAL_FIELD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(sorted(re.escape(item) for item in _SYSTEM_INTERNAL_FIELDS))
    + r")(?![A-Za-z0-9_])"
)
_GENERIC_ERROR_MESSAGES = {
    ErrorCode.NOT_FOUND: "要找的内容不存在或已不可用。",
    ErrorCode.PERMISSION_DENIED: "当前操作没有权限或不允许执行。",
    ErrorCode.DUPLICATE_ENTRY: "和现有数据冲突，这次操作没有保存。请调整后重试。",
    ErrorCode.FILE_TOO_LARGE: "文件太大，请缩小文件后重试。",
    ErrorCode.DB_CONNECTION_ERROR: "数据访问失败，请稍后重试。",
    ErrorCode.DB_QUERY_ERROR: "数据访问失败，请稍后重试。",
    ErrorCode.DB_TRANSACTION_ERROR: "数据访问失败，请稍后重试。",
    ErrorCode.DB_INTEGRITY_ERROR: "和现有数据冲突，这次操作没有保存。请调整后重试。",
}


def _normalized_reason(details: dict) -> str:
    return str(details.get("reason") or "").strip().lower()


def _looks_internal_message(message: str) -> bool:
    return bool(_INTERNAL_ASCII_RE.search(message)) and not re.search(r"[\u4e00-\u9fff]", message)


def _generic_app_error_message(code: ErrorCode) -> str:
    if code in _GENERIC_ERROR_MESSAGES:
        return _GENERIC_ERROR_MESSAGES[code]
    if code.value.startswith("2"):
        return "数据访问失败，请稍后重试。"
    if code.value.endswith("02"):
        return "和现有数据冲突，这次操作没有保存。请调整后重试。"
    if code.value.endswith("03") or code.value.endswith("04") or code.value.endswith("05"):
        return "当前操作无法完成，请调整后重试。"
    return "操作失败，请稍后重试。"


def _looks_internal_non_validation_message(message: str) -> bool:
    return (
        _looks_internal_message(message)
        or _message_mentions_system_internal_field(message)
        or _message_mentions_path_like(message)
    )


def _message_mentions_internal_field(message: str, field: str) -> bool:
    if field in _PUBLIC_LITERAL_MESSAGE_FIELDS:
        return False
    if not _MACHINE_FIELD_RE.match(field):
        return False
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(field)}(?![A-Za-z0-9_])", message) is not None


def _message_mentions_system_internal_field(message: str) -> bool:
    return bool(_SYSTEM_INTERNAL_FIELD_RE.search(message))


def _message_mentions_path_like(message: str) -> bool:
    return bool(_PATH_LIKE_RE.search(message))


def _validation_error_message(exc: AppError, details: dict) -> str:
    reason = _normalized_reason(details)
    field = str(details.get("field") or "").strip()
    reason_messages = {
        "invalid_schedule_rows": "排产结果包含无效排程行，系统已拒绝写入，请检查排产结果后重试。",
        "no_actionable_schedule_rows": "本次排产没有生成可保存的有效排程结果，请检查排产条件后重试。",
        "out_of_scope_schedule_rows": "排产结果超出了本次允许的重排范围，系统已拒绝写入，请刷新数据后重试。",
    }
    if reason in reason_messages:
        return reason_messages[reason]
    if not (
        _looks_internal_non_validation_message(exc.message) or _message_mentions_internal_field(exc.message, field)
    ):
        return exc.message
    if field in _SYSTEM_INTERNAL_FIELDS:
        return "本页数据状态已变化，请刷新页面后重试。"
    field_label = user_field_label(field)
    return f"{field_label}填写不正确，请检查后重试。" if field_label else "参数填写不正确，请检查后重试。"


def _user_visible_app_error_message(exc: AppError, details: dict) -> str:
    if exc.code == ErrorCode.VALIDATION_ERROR:
        return _validation_error_message(exc, details)
    if _looks_internal_non_validation_message(exc.message):
        return _generic_app_error_message(exc.code)
    return exc.message


def user_visible_app_error_message(exc: AppError) -> str:
    details = exc.details if isinstance(exc.details, dict) else {}
    return _user_visible_app_error_message(exc, details)


def _user_visible_app_error_details(details: dict) -> Optional[dict]:
    field = str(details.get("field") or "").strip()
    if field in _SYSTEM_INTERNAL_FIELDS:
        return None
    field_label = user_field_label(field)
    return {"field": field_label} if field_label else None


def build_user_visible_app_error_payload(exc: AppError) -> dict:
    details = exc.details if isinstance(exc.details, dict) else {}
    return error_response(
        exc.code,
        _user_visible_app_error_message(exc, details),
        details=_user_visible_app_error_details(details),
    )
