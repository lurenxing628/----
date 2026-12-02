"""DB-free maintenance receipt transport; never forwards a privileged app request.

The host can also serve RestoreStatusTransport alone when startup refuses a pending journal.
That recovery server must keep the original launcher lock and must not construct the normal app,
open SQLite or start workers.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import TYPE_CHECKING

from werkzeug.wrappers import Response

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import validate_maintenance_job_ref
from core.services.workbench.facts.system_journal import JOURNAL_UNREADABLE_RESULT, SystemMaintenanceJournal

from .workbench_system_restore_view import recovery_response

if TYPE_CHECKING:
    from .workbench_system_restore import WorkbenchSystemRestoreHost

BASE = "/api/workbench/v1/system"
RESTORE_STATUS_ENV = "aps.restore_host_status"
_STATUS_PATH = BASE + "/restore-host"
_JOBS = BASE + "/jobs/"
_RECOVERY_PAGES = ("/", "/workbench", "/workbench/", "/workbench/trial")


def request_restore_status(environ, controller: WorkbenchSystemRestoreHost):
    """One host observation shared by the health and restore WSGI layers."""
    if RESTORE_STATUS_ENV not in environ:
        environ[RESTORE_STATUS_ENV] = controller.static_status()
    return environ[RESTORE_STATUS_ENV]


class RestoreStatusTransport:
    def __init__(self, application, journal_factory, status, static_status, observe_job, logger: logging.Logger):
        self.application = application
        self.journal_factory = journal_factory
        self.status = status
        self.static_status = static_status
        self.observe_job = observe_job
        self.logger = logger

    def __call__(self, environ, start_response):
        return self._route(environ)(environ, start_response)

    def _route(self, environ):
        """The WSGI application answering this request: recovery page, receipt, or the business application."""
        path = environ.get("PATH_INFO", "")
        reading = environ.get("REQUEST_METHOD") == "GET"
        has_query = bool(environ.get("QUERY_STRING"))
        if path == _STATUS_PATH or (self.application is None and path.startswith(_JOBS)):
            if not reading or has_query:
                return self._invalid_receipt_request()
            return self._receipt(path, self._request_status(environ, path))
        status = self._request_status(environ, path)
        stopped = status["state"] != "ready"
        if stopped and reading and path in _RECOVERY_PAGES:
            return recovery_response(
                environ, self.journal_factory, status, self.observe_job, self._format_result, self.logger
            )
        if stopped and reading and path.startswith(_JOBS):
            if has_query:
                return self._invalid_receipt_request()
            return self._receipt(path, status)
        return self._forward(stopped)

    def _invalid_receipt_request(self):
        return self._error("invalid_input", "这个地址只能直接打开查看，不能带查询条件。", 400)

    def _forward(self, stopped):
        # The journal-only recovery host (no application) always reports a stopped state.
        if stopped:
            return self._error("system_restore_stopped", "系统为恢复已停止普通功能。请查看维护记录确认上次结果，并重启本软件；不要重复恢复。", 503)
        return self.application

    def _receipt(self, path, status):
        """Host status or one maintenance job record, read from the external journal only."""
        if path == _STATUS_PATH:
            data = {"kind": "restore_host", "host": status}
        else:
            reference = path[len(_JOBS):]
            try:
                validate_maintenance_job_ref(reference)
            except WorkbenchCommandRejected as exc:
                return self._error(exc.code, str(exc), exc.status)
            try:
                observed_status, row, journal = self.observe_job(reference)
            except (OSError, RuntimeError):
                # 与恢复页同口径：维护记录损坏（RuntimeError）与底层读取失败（OSError）按读不出处理，同时留下原因。
                self.logger.exception("维护结果查询读取维护记录失败：path=%s", path)
                return self._error("maintenance_unconfirmed", JOURNAL_UNREADABLE_RESULT, 503)
            data = self._format_result(row, observed_status, journal)
        return self._response({"ok": True, "schema_version": 1, "data": data, "warnings": [],
                               "meta": {"source": "production", "result_source": "external_maintenance_journal",
                                        "request_ref": uuid.uuid4().hex, "time_basis": "factory_local"}}, 200)

    def _request_status(self, environ, path):
        if path.startswith("/static/"):
            return self.static_status()
        if path == _STATUS_PATH:
            return self.status()
        if RESTORE_STATUS_ENV not in environ:
            environ[RESTORE_STATUS_ENV] = self.static_status()
        return environ[RESTORE_STATUS_ENV]

    @staticmethod
    def _format_result(row, status, journal):
        if row is None:
            return {"kind": "not_recorded", "host": status,
                    "message": "外部维护记录里没有这次操作，不能就此认定没有执行。请重启本软件后再查一次结果。"}
        return {"kind": "file_operation", "operation": journal.public(row), "host": status}

    @staticmethod
    def _response(payload, status):
        return Response(json.dumps(payload, ensure_ascii=True, allow_nan=False), status=status, content_type="application/json",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    def _error(self, code, message, status):
        return self._response({"ok": False, "committed": False, "error": {
            "code": code, "message": message, "fields": [], "retryable": False,
            "request_ref": uuid.uuid4().hex}}, status)


def install_restore_status_transport(app, controller):
    app.wsgi_app = RestoreStatusTransport(
        app.wsgi_app,
        lambda: SystemMaintenanceJournal(controller.journal_dir, controller.db_path),
        lambda: controller.status,
        controller.static_status,
        controller.observe_job,
        app.logger,
    )
