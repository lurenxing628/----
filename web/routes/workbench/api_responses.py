"""Workbench JSON boundaries do not infer a saved result from a redirect or HTML.

信封本体在 web/api_responses.py；这里只负责把领域异常映射成失败信封。
"""

from __future__ import annotations

import uuid
from functools import wraps

from flask import current_app, request
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from core.errors import AppError, BusinessError, ValidationError, app_error_http_status
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from web.api_responses import failure, failure_payload, json_response


def rejection_payload(exc: WorkbenchCommandRejected):
    """The one mapping of a rejection to the failure envelope: its field paths, conflicts and row identity.

    A 500 rejection tells the user to quote the reference below, so the log records that same reference.
    """
    request_ref = uuid.uuid4().hex
    if exc.status >= 500:
        current_app.logger.error("工作台请求失败 code=%s request_ref=%s", exc.code, request_ref, exc_info=exc)
    message = str(exc)
    return failure_payload(
        exc.code,
        message,
        exc.status,
        fields=[{"path": path, "message": message} for path in exc.fields],
        conflicts=exc.conflicts,
        row_number=exc.row_number,
        request_ref=request_ref,
    )


def rejection_failure(exc: WorkbenchCommandRejected):
    return json_response(rejection_payload(exc), status=exc.status)


def domain_failure(exc):
    if isinstance(exc, ValidationError):
        return failure("invalid_input", exc.message, 422, fields=[{"path": exc.field, "message": exc.message}])
    if isinstance(exc, BusinessError):
        missing = app_error_http_status(exc.code) == 404
        return failure("entity_not_found" if missing else "constraint_conflict", exc.message, 404 if missing else 409)
    request_ref = uuid.uuid4().hex
    current_app.logger.exception("工作台读取或领域存储失败 code=%s request_ref=%s", exc.code.value, request_ref)
    return failure("storage_failure", messages.FAILURE, 500, request_ref=request_ref)


def api_endpoint(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except WorkbenchCommandRejected as exc:
            return rejection_failure(exc)
        except AppError as exc:
            return domain_failure(exc)
        except RequestEntityTooLarge:
            return failure("file_too_large", "上传的文件太大，请缩小或拆分文件后重试。", 413)
        except HTTPException as exc:
            return failure(
                "invalid_input", "提交的内容不完整或有多余项，还没有保存。请刷新页面后重新填写。", exc.code or 400
            )
        except Exception:
            request_ref = uuid.uuid4().hex
            current_app.logger.exception(
                "工作台请求发生未预期错误 endpoint=%s request_ref=%s", request.endpoint, request_ref
            )
            return failure("storage_failure", messages.FAILURE, 500, request_ref=request_ref)

    return wrapped


def worded_read_endpoint(failure_message: str):
    """A read endpoint whose unexpected failure is the route's 500 ``failure_message``."""

    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (AppError, HTTPException, WorkbenchCommandRejected):
                raise
            except Exception as exc:
                raise WorkbenchCommandRejected("storage_failure", failure_message, 500) from exc

        return api_endpoint(wrapped)

    return decorate
