"""System-only opaque contexts and response boundary. No shared namespace edits."""

from dataclasses import dataclass
from functools import wraps
from types import MappingProxyType
from typing import Any, Callable, Dict, Literal, Mapping, TypeVar
from uuid import uuid4

from flask import current_app, request
from werkzeug.exceptions import HTTPException

from core.errors import ValidationError
from core.infrastructure.maintenance_lock import MaintenanceWindowError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import MaintenanceAdmissionRejected
from core.services.workbench import messages
from core.services.workbench.facts.system_journal import (
    JOURNAL_UNREADABLE_ADMISSION,
    JOURNAL_UNREADABLE_READ,
    SystemMaintenanceJournal,
)
from web.api_responses import failure, maintenance_detection_failure, query_success
from web.public_token_registry import issue_public_token, resolve_public_token
from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED, restore_host

from .api_responses import rejection_failure
from .read_context import fact_value, unbound_snapshot

SCOPE = "workbench-system-maintenance-v1"
_JOURNAL_UNREADABLE: Dict[str, str] = {
    "read": JOURNAL_UNREADABLE_READ,  # lists, downloads and the token scope
    "admission": JOURNAL_UNREADABLE_ADMISSION,  # new maintenance
}
_Read = TypeVar("_Read")


def system_endpoint(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            response = current_app.make_response(function(*args, **kwargs))
        except WorkbenchCommandRejected as exc:
            response = rejection_failure(exc)
            if isinstance(exc, MaintenanceAdmissionRejected):
                response.headers[MAINTENANCE_ADMISSION_HEADER] = MAINTENANCE_ADMISSION_REJECTED
        except MaintenanceWindowError as exc:
            if exc.code == "lock_state_unavailable":
                response = maintenance_detection_failure(current_app.logger, exc)
            else:
                response = failure(exc.code, exc.message, 503)
                response.headers[MAINTENANCE_ADMISSION_HEADER] = MAINTENANCE_ADMISSION_REJECTED
        except HTTPException as exc:
            response = failure(
                "invalid_input", "提交的内容格式不正确，还没有保存。请刷新页面后重新填写。", exc.code or 400
            )
        except Exception:
            request_ref = uuid4().hex
            current_app.logger.exception("系统工作区请求失败 endpoint=%s request_ref=%s", request.endpoint, request_ref)
            response = failure("storage_failure", messages.FAILURE, 500, request_ref=request_ref)
        if "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    return wrapped


def issue_context(kind, value, *, database):
    """``database`` is the original database scope of the journal read this response already made."""
    return issue_public_token(
        SCOPE,
        MappingProxyType({"database": database, "kind": kind, "value": value}),
        key=(database, kind),
        group=fact_value(value),
        ttl_seconds=900,
    )


@dataclass(frozen=True)
class AdmittedSystemToken:
    """Step-0 admitted system token: carries the original token for in-window liveness recheck and its payload."""

    token: str
    payload: Mapping[str, Any]


def admit_system_token(kind, token) -> AdmittedSystemToken:
    """Step 0 in-memory token admission before taking the maintenance window or reading the journal."""
    try:
        payload = resolve_public_token(SCOPE, token, message=messages.STALE, field="write_token")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("stale_write", messages.STALE) from exc
    if payload["kind"] != kind:
        raise WorkbenchCommandRejected(
            "stale_write", "本页数据已过期，和这次操作对不上，数据没有改动。请刷新页面后重试。"
        )
    return AdmittedSystemToken(token=token, payload=payload)


def _check_database_scope(payload: Mapping[str, Any], database: Any) -> Any:
    if payload["database"] != database:
        raise WorkbenchCommandRejected(
            "stale_write", "本页数据已过期，和这次操作对不上，数据没有改动。请刷新页面后重试。"
        )
    return payload["value"]


def confirm_system_context(admitted: AdmittedSystemToken, *, database):
    """Confirm a Step-0 admitted system token is still live under the maintenance window and matches ``database``."""
    try:
        resolve_public_token(SCOPE, admitted.token, message=messages.STALE, field="write_token")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("stale_write", messages.STALE) from exc
    return _check_database_scope(admitted.payload, database)


def journal():
    return SystemMaintenanceJournal(
        current_app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], current_app.config["DATABASE_PATH"]
    )


def read_journal(read: Callable[[], _Read], *, purpose: Literal["read", "admission"]) -> _Read:
    """Runtime maintenance-record reads of the system maintenance routes (``web/routes/workbench/system_*.py``);
    their job refs were admitted before the read.

    A record that cannot be opened (``OSError``) or is damaged (``RuntimeError``) is unconfirmed evidence: the restore
    host stops as ``capture_maintenance_records`` stops it, and the 503 rejection, logged with its cause by the response
    boundary, answers as ``purpose`` says (see ``_JOURNAL_UNREADABLE``).
    """
    try:
        return read()
    except (OSError, RuntimeError) as exc:
        host = restore_host(current_app)
        if host is not None:
            host.stop_unconfirmed()
        raise WorkbenchCommandRejected("maintenance_unconfirmed", _JOURNAL_UNREADABLE[purpose], 503) from exc


def query_payload(data, as_of):
    return query_success(data, unbound_snapshot(as_of))
