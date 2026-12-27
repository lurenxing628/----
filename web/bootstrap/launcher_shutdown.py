"""DB-free, exact-server stop transport, outside business HTTP admission."""

import json
import logging
import secrets
import sqlite3
import threading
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


class RuntimeHostStopTransport:
    def __init__(self, app):
        self.app = app
        self.server: Optional[BaseWSGIServer] = None
        self._lock = threading.Lock()
        self._requested = False

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO") == "/system/health":
            recovery = bool(self.app.extensions.get("workbench_system_restore_recovery"))
            controller = self.app.extensions.get(RESTORE_HOST_EXTENSION)
            if controller is not None:
                from .workbench_system_restore_status import request_restore_status

                recovery = recovery or bool(request_restore_status(environ, controller).get("restart_required"))
            if recovery:
                payload = {
                    "app": "aps",
                    "status": "recovery_required",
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
        if environ.get("PATH_INFO") != HOST_STOP_PATH:
            return self.app(environ, start_response)
        status, code = self._stop(environ)
        response = Response(
            '{"app":"aps","status":"' + status + '"}',
            status=code,
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
        return response(environ, start_response)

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
