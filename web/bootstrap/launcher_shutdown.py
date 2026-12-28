"""DB-free, exact-server stop transport, outside business HTTP admission."""

import json
import logging
import secrets
import sqlite3
import threading
import uuid
from typing import Optional

from werkzeug.serving import BaseWSGIServer
from werkzeug.wrappers import Response

from core.infrastructure.backup import BackupManager
from core.infrastructure.maintenance_lock import MaintenanceWindowError
from web.runtime_host import (
    RESTORE_HOST_EXTENSION,
    is_local_shutdown_peer,
    resolve_bound_host,
    runtime_identity,
)

HOST_STOP_PATH = "/system/runtime/host-stop"
RESTORE_HOST_RESTART_PATH = "/api/workbench/v1/system/restore-host/restart"


class RuntimeHostStopTransport:
    def __init__(self, app, *, restart_supported: bool = False):
        self.app = app
        self.server: Optional[BaseWSGIServer] = None
        self.restart_supported = bool(restart_supported)
        self._lock = threading.Lock()
        self._requested = False
        self._restart_requested = False

    @property
    def restart_requested(self) -> bool:
        with self._lock:
            return self._restart_requested

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO")
        if path == "/system/health":
            cold_recovery = bool(self.app.extensions.get("workbench_system_restore_recovery"))
            controller = self.app.extensions.get(RESTORE_HOST_EXTENSION)
            recovery = cold_recovery
            host_state: Optional[str] = "recovery_required" if cold_recovery else None
            if controller is not None:
                from .workbench_system_restore_status import request_restore_status

                restore_status = request_restore_status(environ, controller)
                if restore_status["restart_required"]:
                    recovery = True
                    if host_state is None:
                        host_state = str(restore_status["state"])
            if recovery:
                payload = {
                    "app": "aps",
                    "status": "recovery_required",
                    "host_state": host_state,
                    "contract_version": 1,
                    "operations_available": False,
                }
                payload.update(runtime_identity(self.app))
                return Response(
                    json.dumps(payload, allow_nan=False),
                    status=503,
                    content_type="application/json",
                    headers={"Cache-Control": "no-store"},
                )(environ, start_response)
        if path == RESTORE_HOST_RESTART_PATH:
            return self._restart(environ)(environ, start_response)
        if path != HOST_STOP_PATH:
            return self.app(environ, start_response)
        status, code = self._stop(environ)
        response = Response(
            '{"app":"aps","status":"' + status + '"}',
            status=code,
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
        return response(environ, start_response)

    @staticmethod
    def _restart_error(code: str, message: str, status: int) -> Response:
        payload = {
            "ok": False,
            "committed": False,
            "error": {
                "code": code,
                "message": message,
                "fields": [],
                "retryable": False,
                "request_ref": uuid.uuid4().hex,
            },
        }
        return Response(
            json.dumps(payload, allow_nan=False),
            status=status,
            content_type="application/json",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    def _restart(self, environ) -> Response:
        bound_host = resolve_bound_host(environ, server=self.server)
        if not is_local_shutdown_peer(environ.get("REMOTE_ADDR"), bound_host=bound_host):
            return self._restart_error("forbidden", "仅允许本机页面发起重启请求。", 403)
        if environ.get("HTTP_X_APS_RESTART") != "1":
            return self._restart_error("forbidden", "缺少本机重启确认标识，请求已拒绝。", 403)
        content_type = str(environ.get("CONTENT_TYPE", "")).split(";", 1)[0].strip().lower()
        if (environ.get("REQUEST_METHOD"), bool(environ.get("QUERY_STRING")), content_type) != (
            "POST",
            False,
            "application/json",
        ):
            return self._restart_error("invalid_input", "重启请求格式无效，请使用本机工作台操作。", 400)
        if self.app.extensions.get("workbench_system_restore_recovery"):
            return self._restart_error(
                "restart_conflict",
                "当前处于恢复保护状态，不能自动重启，请先核对维护记录再手动处理。",
                409,
            )
        controller = self.app.extensions.get(RESTORE_HOST_EXTENSION)
        if controller is None or controller.static_status()["state"] != "restart_required":
            return self._restart_error(
                "restart_conflict",
                "当前无需重启，仅在备份恢复完成后允许网页内自动重启。",
                409,
            )
        with self._lock:
            if self.server is None or not self.restart_supported:
                return self._restart_error(
                    "restart_unavailable",
                    "当前运行方式不支持网页内自动重启，请手动关闭后重新打开本软件。",
                    503,
                )
            if not self._requested:
                self._requested = True
                self._restart_requested = True
                threading.Thread(target=self.server.shutdown, name="runtime-host-restart", daemon=True).start()
            elif not self._restart_requested:
                return self._restart_error(
                    "restart_unavailable",
                    "本软件正在关闭，无法执行自动重启。",
                    503,
                )
        payload = {
            "ok": True,
            "data": {
                "restarting": True,
                "previous_instance_id": runtime_identity(self.app)["instance_id"],
            },
        }
        return Response(
            json.dumps(payload, allow_nan=False),
            status=202,
            content_type="application/json",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Connection": "close",
            },
        )

    def _stop(self, environ):
        expected = str(self.app.config.get("APS_RUNTIME_SHUTDOWN_TOKEN") or "")
        provided = str(environ.get("HTTP_X_APS_SHUTDOWN_TOKEN") or "")
        bound_host = resolve_bound_host(environ, server=self.server)
        if (
            not is_local_shutdown_peer(environ.get("REMOTE_ADDR"), bound_host=bound_host)
            or not expected
            or not provided
            or not secrets.compare_digest(expected, provided)
        ):
            return "forbidden", 403
        if (
            environ.get("REQUEST_METHOD") != "POST"
            or environ.get("QUERY_STRING")
            or environ.get("CONTENT_LENGTH", "") not in ("", "0")
            or environ.get("HTTP_TRANSFER_ENCODING")
        ):
            return "invalid_stop_request", 400
        with self._lock:
            if self.server is None:
                return "shutdown_unavailable", 503
            if not self._requested:
                self._requested = True
                threading.Thread(target=self.server.shutdown, name="runtime-host-stop", daemon=True).start()
        # This is acceptance, NOT proof of HTTP/worker drain or lock release.
        return "shutting_down", 202


class RuntimeExitBackupManager(BackupManager):
    def __init__(self, app):
        super().__init__(db_path=app.config["DATABASE_PATH"], backup_dir=app.config["BACKUP_DIR"], logger=app.logger)
        self.app = app


def drain_before_exit_backup(manager) -> bool:
    from .workbench_request_lifecycle import lookup_workbench_request_lifecycle
    from .workbench_run_runtime import stop_workbench_runs_for_database
    from .workbench_system_restore_recovery import exit_backup_ready

    if not exit_backup_ready(manager):
        return False
    gate = lookup_workbench_request_lifecycle(manager.db_path)
    if gate is not None and gate.shutdown(wait=True) is not True:
        raise RuntimeError("HTTP responses or database connections have not safely finished")
    if stop_workbench_runs_for_database(manager.db_path) is not True:
        raise RuntimeError("Workbench background worker has not stopped")
    return exit_backup_ready(manager)


def read_exit_backup_enabled(manager, connect):
    """True/False 是读到的开关；None 表示读取没有完整确认（读失败，或配置连接没能确认关闭），不做退出备份。"""
    conn = None
    try:
        conn = connect(manager.db_path)
        from core.services.system.system_config_service import SystemConfigService

        enabled = SystemConfigService(conn, logger=manager.logger).is_auto_backup_enabled()
    except Exception as exc:
        manager.logger.error("读取退出自动备份配置失败：" + str(exc))
        enabled = None
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error as exc:
            manager.logger.error("关闭退出自动备份配置连接失败，本次不做退出备份：" + str(exc))
            return None
    return enabled


def run_exit_backup(manager, is_enabled):
    try:
        if not drain_before_exit_backup(manager):
            manager.logger.info("退出自动备份已跳过：恢复操作已结束，等待重启。")
            return False
        enabled = is_enabled(manager)
    except Exception as exc:
        manager.logger.error("退出自动备份已跳过：维护状态或停止屏障未核实：" + str(exc))
        return False
    if enabled is not True:
        if enabled is None:
            manager.logger.warning("退出自动备份已跳过：读取配置失败。")
        else:
            manager.logger.info("退出自动备份已跳过：auto_backup_enabled=no。")
        return False
    try:
        manager.backup(suffix="exit")
        return True
    except MaintenanceWindowError as exc:
        manager.logger.log(
            logging.WARNING if exc.code == "busy" else logging.ERROR, "退出自动备份已跳过：" + exc.message
        )
        return False
    except Exception as exc:
        manager.logger.error("退出自动备份失败：" + str(exc))
        return False
