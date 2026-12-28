"""System maintenance commands; restore runs only through the explicit restore host."""

import os
from contextlib import contextmanager, nullcontext
from uuid import uuid4

from flask import current_app, g, request

from core.infrastructure.backup import BackupManager, admit_backup, backup_file_io_lock
from core.infrastructure.maintenance_lock import maintenance_window, reserve_maintenance_mutex
from core.infrastructure.migration_state import OLDER_VERSION_GUIDANCE
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.safe_files import remove_fixed_file
from core.infrastructure.sqlite_integrity import BackupIntegrityError, BackupVersionIncompatibleError
from core.models.workbench_command import SHAPE_REJECTED
from core.models.workbench_system import (
    RESTORE_DISABLED,
    MaintenanceAdmissionRejected,
    admit_file_action_input,
)
from core.services.workbench.system.config import SystemConfigWorkspace, admit_config_save
from core.services.workbench.system.files import SystemFileWorkspace, audit_backup_operation
from core.shared.key_sets import keys_conform
from web.api_responses import failure, json_response
from web.runtime_host import restore_host, wall_clock

from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .request_params import current_snapshot_time
from .system_context import (
    admit_backup_ref,
    confirm_backup_ref,
    journal,
    query_payload,
    read_journal,
    system_endpoint,
)

_UNREADABLE = "提交的内容格式不正确，数据没有改动。请刷新页面后重新填写。"
_COMMAND = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE, incomplete=SHAPE_REJECTED)
_BACKUP_IMPORT_CHUNK_BYTES = 1024 * 1024
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_MIN_BYTES = 100
_IMPORT_INVALID_BACKUP = (
    "所选文件不是有效的备份文件，或文件内容损坏、结构不完整，未能导入。请核对后重新选择完整备份文件。"
)
_IMPORT_TOO_LARGE = "上传的文件太大，无法导入，请核对文件大小后重试。"


def _admit_system_body(*, with_request_key: bool):
    """Single pre-lock admission for system JSON requests and their ``input`` dictionary."""
    if request.mimetype != "application/json":
        rejecter(_UNREADABLE)()
    if with_request_key:
        body = command_body(_COMMAND)
    else:
        body = read_json_body(_COMMAND)
        if not keys_conform(body, ("input",)):
            rejecter(_COMMAND.incomplete)()
    if type(body["input"]) is not dict:
        rejecter(_COMMAND.incomplete)()
    return body


@system_endpoint
def system_config_save():
    body = _admit_system_body(with_request_key=True)
    values, expected_config_digest = admit_config_save(body["input"])

    @contextmanager
    def window():
        with maintenance_window(current_app.config["DATABASE_PATH"]):
            yield read_journal(journal().admission)

    with reserve_maintenance_mutex(current_app.config["DATABASE_PATH"]) as reserved:
        blocked = current_app.extensions["aps.check_maintenance_gate"](force_active=not reserved)
        if blocked is not None:
            return blocked
        conn = current_app.extensions["aps.ensure_request_db"]()
        service = SystemConfigWorkspace(conn, current_app.logger, current_app.config["BACKUP_KEEP_DAYS"])
        result = service.save_admitted(
            values=values,
            expected_config_digest=expected_config_digest,
            window=window,
        )
    return json_response(result)


def _file_service():
    return SystemFileWorkspace(
        database_path=current_app.config["DATABASE_PATH"],
        backup_dir=current_app.config["BACKUP_DIR"],
        journal_dir=current_app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"],
        logger=current_app.logger,
        clock=wall_clock(current_app),
    )


def _audit_file(**values):
    # Restore audit connections are owned and tracked by the restore host.
    return audit_backup_operation(g.db, current_app.logger, **values)


def _no_backup_guard(_database_scope):
    return None


def _backup_guard(backup_ticket):
    def guard(database_scope):
        return confirm_backup_ref(backup_ticket, database=database_scope)

    return guard


@system_endpoint
def system_file_action(action):
    body = _admit_system_body(with_request_key=False)
    admitted_input = admit_file_action_input(action, body["input"])
    host = restore_host(current_app)
    # The file service owns each action's maintenance window; restore releases it before the host waits for other
    # admitted requests, whose maintenance/write work must finish.
    # 回执描述的是维护操作做完后的状态，时刻在命令执行完、组装响应时取。
    if action == "restore":
        if host is None:
            raise MaintenanceAdmissionRejected("maintenance_unavailable", RESTORE_DISABLED)
        backup_ticket = admit_backup_ref(admitted_input["backup_ref"])
        service = _file_service()
        result = host.execute(
            service,
            guard=_backup_guard(backup_ticket),
            audit=host.audit_restore_result,
            job_ref=admitted_input["job_ref"],
        )
        return query_payload(
            {"kind": "file_operation", "operation": result, "host": host.status}, current_snapshot_time()
        )
    service = _file_service()
    if action == "create":
        guard = _no_backup_guard
        file_lock = nullcontext()
    else:
        backup_ticket = admit_backup_ref(admitted_input["backup_ref"])
        guard = _backup_guard(backup_ticket)
        # 手动删除先拿目标旧备份路径的细粒度文件锁，再进写门与维护窗：同文件正在下载时等待发生在维护窗之外，宿主维持 200 ready。
        file_lock = backup_file_io_lock(os.path.join(service.backup_dir, backup_ticket.payload["value"]["filename"]))
    values = {
        "action": action,
        "guard": guard,
        "audit": _audit_file,
        "job_ref": admitted_input["job_ref"],
        "note": admitted_input["note"],
    }
    with file_lock:
        result = host.execute_file(service, **values) if host is not None else service.execute(**values)
    return query_payload({"kind": "file_operation", "operation": result}, current_snapshot_time())


def _write_backup_import_stream(tmp_path, first, content_length, max_bytes):
    total = len(first)
    if max_bytes is not None and total > max_bytes:
        return total, failure("file_too_large", _IMPORT_TOO_LARGE, 413)
    with open(tmp_path, "xb") as handle:
        handle.write(first)
        while True:
            chunk = request.stream.read(_BACKUP_IMPORT_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                return total, failure("file_too_large", _IMPORT_TOO_LARGE, 413)
            handle.write(chunk)
    if content_length is not None and total != content_length:
        return total, failure("invalid_input", "上传的文件内容不完整，未能导入，请重新选择备份文件再试。", 400)
    return total, None


def _verify_imported_backup(tmp_path):
    try:
        admitted = admit_backup(tmp_path)
    except BackupVersionIncompatibleError as exc:
        current_app.logger.error("导入的备份版本不兼容，已拒绝导入：%s", exc)
        if exc.mismatch_kind == "older_version":
            message = (
                f"所选备份是 v{exc.actual_version} 旧版数据，与当前程序支持的版本 v{exc.expected_version} 不兼容，"
                "不支持旧版升级迁移，无法导入。" + OLDER_VERSION_GUIDANCE
            )
        else:
            message = (
                f"所选备份是 v{exc.actual_version} 新版数据，高于当前程序支持的版本 v{exc.expected_version}，"
                "版本不兼容，不支持降级导入，请升级程序后再试。"
            )
        return failure("backup_version_incompatible", message, 409)
    except BackupIntegrityError as exc:
        current_app.logger.error("导入的备份未通过完整性与结构检查，已拒绝导入：%s", exc)
        return failure("backup_integrity_failed", _IMPORT_INVALID_BACKUP, 422)
    admitted.connection.close()
    return None


@system_endpoint
def system_backup_import():
    if request.args or request.mimetype != "application/octet-stream":
        return failure("invalid_input", "导入方式或参数不正确，未能导入备份，请刷新页面后重试。", 400)
    if request.headers.get("X-APS-Import") != "1":
        return failure("forbidden", "当前操作未通过来源校验，无法导入备份。", 403)
    max_bytes = request.max_content_length
    content_length = request.content_length
    if content_length is not None and max_bytes is not None and content_length > max_bytes:
        return failure("file_too_large", _IMPORT_TOO_LARGE, 413)
    if content_length is not None and content_length < _SQLITE_HEADER_MIN_BYTES:
        return failure("backup_integrity_failed", _IMPORT_INVALID_BACKUP, 422)
    first = request.stream.read(_BACKUP_IMPORT_CHUNK_BYTES)
    if len(first) < _SQLITE_HEADER_MIN_BYTES or first[:16] != _SQLITE_MAGIC:
        return failure("backup_integrity_failed", _IMPORT_INVALID_BACKUP, 422)
    backup_dir = current_app.config["BACKUP_DIR"]
    os.makedirs(backup_dir, exist_ok=True)
    tmp_path = os.path.join(backup_dir, f".import_{uuid4().hex[:8]}.db.tmp")
    published = False
    try:
        total, stream_error = _write_backup_import_stream(tmp_path, first, content_length, max_bytes)
        if stream_error is not None:
            return stream_error
        admit_error = _verify_imported_backup(tmp_path)
        if admit_error is not None:
            return admit_error
        target_name = BackupManager.format_filename("manual_import_" + uuid4().hex[:8], now=wall_clock(current_app)())
        target_path = os.path.join(backup_dir, target_name)
        with backup_file_io_lock(target_path):
            os.replace(tmp_path, target_path)
        published = True
    finally:
        if not published:
            remove_fixed_file(tmp_path)
        remove_fixed_file(tmp_path + "-wal")
        remove_fixed_file(tmp_path + "-shm")
    conn = current_app.extensions["aps.ensure_request_db"]()
    OperationLogger(conn, current_app.logger).info(
        module="system",
        action="import",
        target_type="backup",
        target_id=target_name,
        detail={"filename": target_name, "size_bytes": total},
    )
    return query_payload({"filename": target_name, "size_bytes": total}, current_snapshot_time())
