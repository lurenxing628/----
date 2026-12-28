"""System-only opaque backup handles and response boundary. No shared namespace edits."""

from dataclasses import dataclass
from functools import wraps
from types import MappingProxyType
from typing import Any, Callable, Mapping, TypeVar
from uuid import uuid4

from flask import current_app, request
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from core.infrastructure.maintenance_lock import MaintenanceWindowError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import MaintenanceAdmissionRejected
from core.services.workbench import messages
from core.services.workbench.facts.system_journal import (
    JOURNAL_UNREADABLE_READ,
    JournalReadError,
    SystemMaintenanceJournal,
)
from web.api_responses import failure, query_success
from web.public_token_registry import preview_digest
from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED, restore_host

from .api_responses import rejection_failure
from .write_context import admit_preview, retain_preview

SCOPE = "workbench-system-backup-v1"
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
            response = failure(exc.code, exc.message, 503)
            response.headers[MAINTENANCE_ADMISSION_HEADER] = MAINTENANCE_ADMISSION_REJECTED
        except RequestEntityTooLarge:
            response = failure("file_too_large", "上传的文件太大，无法导入，请核对文件大小后重试。", 413)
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


def issue_backup_ref(value: Mapping[str, Any], *, database: Any) -> str:
    """Register a listed backup handle in ``PreviewRegistry`` bound to ``database`` and the file signature."""
    payload = {"database": database, "value": value}
    return retain_preview(
        SCOPE,
        target_identity=("backup", database, value["filename"], value["signature"]),
        normalized_input=MappingProxyType(payload),
        preview_output_digest=preview_digest(payload),
    )


@dataclass(frozen=True)
class AdmittedBackupRef:
    """Step-0 admitted backup handle: carries the opaque ref for in-window liveness recheck and its payload."""

    token: str
    payload: Mapping[str, Any]


def admit_backup_ref(backup_ref: Any) -> AdmittedBackupRef:
    """Step 0 in-memory backup handle admission before taking the maintenance window or reading the journal."""
    record = admit_preview(
        SCOPE,
        backup_ref,
        stale_message=messages.STALE,
        mismatch_message="本页数据已过期，和这次操作对不上，数据没有改动。请刷新页面后重试。",
    )
    return AdmittedBackupRef(token=backup_ref, payload=record.normalized_input)


def confirm_backup_ref(admitted: AdmittedBackupRef, *, database: Any):
    """Confirm a Step-0 admitted backup handle is still live under the maintenance window and matches ``database``."""
    admit_preview(SCOPE, admitted.token, stale_message=messages.STALE)
    if admitted.payload["database"] != database:
        raise WorkbenchCommandRejected(
            "stale_write", "本页数据已过期，和这次操作对不上，数据没有改动。请刷新页面后重试。"
        )
    return admitted.payload["value"]


def journal():
    return SystemMaintenanceJournal(
        current_app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], current_app.config["DATABASE_PATH"]
    )


def read_journal(read: Callable[[], _Read]) -> _Read:
    """Runtime maintenance-record reads of the system maintenance routes (``web/routes/workbench/system_*.py``);
    their job refs were admitted before the read.

    Only ``JournalReadError`` (unreadable/damaged maintenance journal) or ``MaintenanceAdmissionRejected``
    (unconfirmed/unfinished maintenance from an admission boundary) stops the restore host, matching
    ``capture_maintenance_records``. Other storage/file/projection errors propagate to the regular error boundary.
    """
    try:
        return read()
    except MaintenanceAdmissionRejected:
        host = restore_host(current_app)
        if host is not None:
            host.stop_unconfirmed()
        raise
    except JournalReadError as exc:
        host = restore_host(current_app)
        if host is not None:
            host.stop_unconfirmed()
        raise WorkbenchCommandRejected("maintenance_unconfirmed", JOURNAL_UNREADABLE_READ, 503) from exc


def query_payload(data, as_of):
    return query_success(data, as_of)
