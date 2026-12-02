"""System maintenance commands; restore runs only through the explicit restore host."""

import os
from contextlib import contextmanager, nullcontext

from flask import current_app, g, request

from core.infrastructure.backup import backup_file_io_lock
from core.infrastructure.maintenance_lock import maintenance_window, reserve_maintenance_mutex
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.models.workbench_system import RESTORE_DISABLED, is_maintenance_job_ref, system_object
from core.services.workbench.system.config import SystemConfigWorkspace, admit_config_save
from core.services.workbench.system.files import SystemFileWorkspace, audit_backup_operation
from core.shared.key_sets import keys_conform
from web.api_responses import json_response
from web.runtime_host import restore_host, wall_clock

from .read_context import current_snapshot_time
from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .system_context import (
    admit_system_token,
    confirm_system_context,
    journal,
    query_payload,
    read_journal,
    system_endpoint,
)

_UNREADABLE = "提交的内容格式不正确，数据没有改动。请刷新页面后重新填写。"
_STALE = "本页数据已过期，数据没有改动。请刷新页面后重试。"
_COMMAND = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE, incomplete=SHAPE_REJECTED)


def _admit_system_body(*, with_request_key: bool, input_keys=None):
    """Single pre-lock admission for system JSON requests and their ``input`` dictionary."""
    if request.mimetype != "application/json":
        rejecter(_UNREADABLE)()
    if with_request_key:
        body = command_body(_COMMAND, stale=_STALE)
    else:
        body = read_json_body(_COMMAND)
        if not keys_conform(body, ("write_token", "input")):
            rejecter(_COMMAND.incomplete)()
        if type(body["write_token"]) is not str or not body["write_token"]:
            rejecter(_STALE)()
    if input_keys is not None:
        system_object(body["input"], input_keys)
    return body


@system_endpoint
def system_config_save():
    body = _admit_system_body(with_request_key=True)
    values, intent = admit_config_save(body["input"])

    @contextmanager
    def window():
        with maintenance_window(current_app.config["DATABASE_PATH"], logger=current_app.logger, action="workbench_config"):
            yield read_journal(journal().readiness, purpose="admission")

    with reserve_maintenance_mutex() as reserved:
        blocked = current_app.extensions["aps.check_maintenance_gate"](force_active=not reserved)
        if blocked is not None:
            return blocked
        conn = current_app.extensions["aps.ensure_request_db"]()
        service = SystemConfigWorkspace(conn, current_app.logger, current_app.config["BACKUP_KEEP_DAYS"])

        def guard(readiness, ticket):
            readiness.assert_ready()
            return service.check(confirm_system_context(ticket, database=readiness.database_scope))

        result = service.save_admitted(
            request_key=body["request_key"],
            values=values,
            intent=intent,
            admit_ticket=lambda: admit_system_token("config", body["write_token"]),
            window=window,
            guard=guard,
        )
    return json_response(result)


@system_endpoint
def system_job_result(job_ref):
    if not is_maintenance_job_ref(job_ref):
        raise WorkbenchCommandRejected("invalid_input", "这条维护记录的编号已失效，详情没有打开。请刷新页面后重新选择。", 400)
    as_of = current_snapshot_time()
    records = journal()
    row = read_journal(lambda: records.lookup_job(job_ref), purpose="result")
    if row is not None:
        return query_payload({"kind": "file_operation", "operation": records.public(row)}, as_of)
    raise WorkbenchCommandRejected("entity_not_found", "找不到这条维护记录，详情没有打开。请刷新页面后重新选择。", 404)


def _file_service():
    return SystemFileWorkspace(database_path=current_app.config["DATABASE_PATH"], backup_dir=current_app.config["BACKUP_DIR"],
                               journal_dir=current_app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], logger=current_app.logger,
                               clock=wall_clock(current_app))


def _audit_file(**values):
    # Restore audit connections are owned and tracked by the restore host.
    return audit_backup_operation(g.db, current_app.logger, **values)


def _admit_backup_file_tickets(body):
    """锁前 Step-0 纯内存预准入：过期/错动作/不匹配令牌直接 409 stale_write，绝不抢占 .maintenance.lock 误伤并发请求 503。"""
    backup_ref = body["input"]["backup_ref"]
    write_ticket = admit_system_token("file", body["write_token"])
    if write_ticket.payload["value"] != backup_ref:
        raise WorkbenchCommandRejected("stale_write", "本页数据已过期，所选备份和确认内容对不上，备份没有改动。请刷新页面后重新选择备份。")
    return write_ticket, admit_system_token("backup", backup_ref)


def _file_guard(write_ticket, backup_ticket):
    def guard(database_scope):
        confirm_system_context(write_ticket, database=database_scope)
        if backup_ticket is None:
            return None
        return confirm_system_context(backup_ticket, database=database_scope)

    return guard


@system_endpoint
def system_file_action(action):
    body = _admit_system_body(with_request_key=False, input_keys=() if action == "create" else ("backup_ref",))
    host = restore_host(current_app)
    # The file service owns each action's maintenance window; restore releases it before the host waits for other
    # admitted requests, whose maintenance/write work must finish.
    # 回执描述的是维护操作做完后的状态，时刻在命令执行完、组装响应时取。
    if action == "restore":
        if host is None:
            raise WorkbenchCommandRejected("maintenance_unavailable", RESTORE_DISABLED, 503)
        write_ticket, backup_ticket = _admit_backup_file_tickets(body)
        service = _file_service()
        result = host.execute(service, guard=_file_guard(write_ticket, backup_ticket), audit=host.audit_restore_result)
        return query_payload({"kind": "file_operation", "operation": result, "host": host.status}, current_snapshot_time())
    service = _file_service()
    if action == "create":
        write_ticket, backup_ticket = admit_system_token("create", body["write_token"]), None
        file_lock = nullcontext()
    else:
        write_ticket, backup_ticket = _admit_backup_file_tickets(body)
        # 手动删除先拿目标旧备份路径的细粒度文件锁，再进写门与维护窗：同文件正在下载时等待发生在维护窗之外，宿主维持 200 ready。
        file_lock = backup_file_io_lock(os.path.join(service.backup_dir, backup_ticket.payload["value"]["filename"]))
    values = {"action": action, "guard": _file_guard(write_ticket, backup_ticket), "audit": _audit_file}
    with file_lock:
        result = host.execute_file(service, **values) if host is not None else service.execute(**values)
    return query_payload({"kind": "file_operation", "operation": result}, current_snapshot_time())
