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
from web.runtime_host import MAINTENANCE_ADMISSION_HEADER, MAINTENANCE_ADMISSION_REJECTED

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
        if path == _STATUS_PATH or path.startswith(_JOBS):
            if not reading or has_query:
                return self._invalid_receipt_request()
            status = self._request_status(environ, path) if path == _STATUS_PATH else None
            return self._receipt(path, status)
        status = self._request_status(environ, path)
        stopped = status["state"] != "ready"
        if stopped and reading and path in _RECOVERY_PAGES:
            return recovery_response(
                environ, self.journal_factory, status, self.observe_job, self._format_result, self.logger
            )
        return self._forward(stopped)

    def _invalid_receipt_request(self):
        return self._error("invalid_input", "这个地址只能直接打开查看，不能带查询条件。", 400)

    def _forward(self, stopped):
        # The journal-only recovery host (no application) always reports a stopped state.
        if stopped:
            return self._error(
                "system_restore_stopped",
                "系统为恢复已停止普通功能。请查看维护记录确认上次结果，并重启本软件；不要重复恢复。",
                503,
                admission_rejected=True,
            )
        return self.application

    def _receipt(self, path, status):
        """Host status or one maintenance job record, read from the external journal only."""
        if path == _STATUS_PATH:
            data = {"kind": "restore_host", "host": status}
        else:
            reference = path[len(_JOBS) :]
            try:
                validate_maintenance_job_ref(reference)
            except WorkbenchCommandRejected as exc:
                return self._error(exc.code, str(exc), exc.status)
            try:
                observed_status, row, journal = self.observe_job(reference)
            except (OSError, RuntimeError):
                # 与恢复页同口径：维护记录损坏（RuntimeError）与底层读取失败（OSError）按读不出处理，同时留下原因。
                request_ref = uuid.uuid4().hex
                self.logger.exception("维护结果查询读取维护记录失败：path=%s request_ref=%s", path, request_ref)
                return self._error("maintenance_unconfirmed", JOURNAL_UNREADABLE_RESULT, 503, request_ref=request_ref)
            data = self._format_result(row, observed_status, journal)
        return self._response(
            {
                "ok": True,
                "schema_version": 1,
                "data": data,
                "warnings": [],
                "meta": {
                    "source": "production",
                    "result_source": "external_maintenance_journal",
                    "request_ref": uuid.uuid4().hex,
                    "time_basis": "factory_local",
                },
            },
            200,
        )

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
            message = (
                "外部维护记录里暂未查到这次操作，操作可能仍在排队或尚未写入记录，不能就此认定没有执行。请稍后再次核对结果。"
                if status["state"] == "ready"
                else "外部维护记录里没有这次操作，不能就此认定没有执行。请重启本软件后再查一次结果。"
            )
            return {"kind": "not_recorded", "host": status, "message": message}
        return {"kind": "file_operation", "operation": journal.public(row), "host": status}

    @staticmethod
    def _response(payload, status, *, extra_headers=None):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if extra_headers:
            headers.update(extra_headers)
        return Response(
            json.dumps(payload, ensure_ascii=True, allow_nan=False),
            status=status,
            content_type="application/json",
            headers=headers,
        )

    def _error(self, code, message, status, *, request_ref=None, admission_rejected=False):
        extra_headers = {MAINTENANCE_ADMISSION_HEADER: MAINTENANCE_ADMISSION_REJECTED} if admission_rejected else None
        return self._response(
            {
                "ok": False,
                "committed": False,
                "error": {
                    "code": code,
                    "message": message,
                    "fields": [],
                    "retryable": False,
                    "request_ref": uuid.uuid4().hex if request_ref is None else request_ref,
                },
            },
            status,
            extra_headers=extra_headers,
        )


def install_restore_status_transport(app, controller):
    app.wsgi_app = RestoreStatusTransport(
        app.wsgi_app,
        lambda: SystemMaintenanceJournal(controller.journal_dir, controller.db_path),
        lambda: controller.status,
        controller.static_status,
        controller.observe_job,
        app.logger,
    )
