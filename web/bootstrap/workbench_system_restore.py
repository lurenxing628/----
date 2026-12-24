"""HTTP restore host; never acquire/release launcher locks or restart a worker.

Integration contract (owned by factory/entrypoint, not this module):
* At startup, BEFORE the first DB open/migration/worker, call the external
  assert_system_maintenance_ready(database_path, journal_dir) hook. Check it
  before automatic exit backups too, not inside the restore's owned DB access.
* Install the real request lifecycle, then the real run runtime with the original
  launcher lock payload; install_workbench_system_restore_host(app, runtime=...)
  must run before serving HTTP.
* After any accepted restore, restart the PROCESS, not just the browser or Flask
  app. Keep the original launcher locks until HTTP and worker shutdown prove done.
  Pending/unreadable journals must block startup and automatic exit backups.
* The outer WSGI result transport reads only the external journal. It cannot
  admit a business request, mount g.db, dispatch work, resume, or replay a write.
  Even /system/runtime/shutdown is blocked: the host must provide a server-side
  lifecycle stop, then join HTTP and worker barriers before releasing locks.
"""

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from typing import Any, Dict, List, Tuple

from flask import g, has_request_context

from core.infrastructure.database import get_connection
from core.infrastructure.maintenance_lock import (
    MaintenanceWindowError,
    has_active_maintenance_lock,
    maintenance_window,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import TERMINAL_STATES, MaintenanceAdmissionRejected
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.facts.system_journal import (
    JOURNAL_UNREADABLE_READ,
    MaintenanceReadiness,
    SystemMaintenanceJournal,
)
from core.services.workbench.system.files import (
    SystemFileWorkspace,
    audit_backup_operation,
    maintenance_unconfirmed_error,
)
from web.runtime_host import (
    RESTORE_HOST_EXTENSION,
    SystemRestoreHost,
    normalize_runtime_db_path,
    wall_clock,
)

from .workbench_request_lifecycle import (
    WorkbenchRequestLifecycle,
    close_workbench_request_connection,
    lookup_workbench_request_lifecycle,
    track_workbench_request_connection,
)
from .workbench_request_lifecycle_state import current_frame
from .workbench_run_runtime import WorkbenchRunRuntime
from .workbench_run_runtime_lock import RunRuntimeLockProof, RunRuntimeOwnershipError
from .workbench_system_restore_status import RestoreStatusTransport, install_restore_status_transport


class WorkbenchSystemRestoreHost(SystemRestoreHost):
    def __init__(self, app, runtime):
        self.app, self.runtime = app, runtime
        self.db_path = normalize_runtime_db_path(app.config["DATABASE_PATH"])
        self.journal_dir = app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
        self.gate = app.extensions.get("workbench_request_lifecycle")
        self._lock = threading.RLock()
        self._journal_gate = threading.Condition()
        self._active_captures = 0
        self._active_writers = 0
        self._state, self._job_ref = "ready", None
        self.timeout = float(app.config.get("WORKBENCH_SYSTEM_RESTORE_DRAIN_TIMEOUT", 30))
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Restore drain timeout must be finite and positive")
        if (
            not isinstance(self.gate, WorkbenchRequestLifecycle)
            or not isinstance(runtime, WorkbenchRunRuntime)
            or runtime.app is not app
            or runtime.db_path != self.db_path
            or not isinstance(runtime.proof, RunRuntimeLockProof)
        ):
            raise RunRuntimeOwnershipError("Restore host ownership/configuration is missing or changed")
        self.verify()
        if not runtime.ready or self.gate.status["state"] != "accepting":
            raise RuntimeError("Restore requires a ready managed runtime and accepting HTTP lifecycle")
        if app.extensions.pop("workbench_startup_maintenance_verified", None) is not True:
            raise RuntimeError("Startup maintenance check must succeed before installing restore host")

    @property
    def status(self):
        return self._status()

    def _status_payload_locked(self, *, operations_available: bool):
        return {
            "state": self._state,
            "job_ref": self._job_ref,
            "restart_required": self._state != "ready",
            "automatic_resume": False,
            "operations_available": operations_available,
            "result_source": "external_maintenance_journal",
            "references": "reload_from_database_after_process_restart",
            "receipt_policy": "file_results_from_journal_database_receipts_from_current_database",
        }

    def _static_status_locked(self):
        return self._status_payload_locked(operations_available=False)

    def static_status(self):
        """Static files need the host's stop state, not database lock-file reads."""
        with self._lock:
            return self._static_status_locked()

    def observe_job(self, job_ref: str):
        """Atomically observe host status and one job record under the fixed ``_lock -> _JOURNAL_IO_LOCK`` order."""
        journal = SystemMaintenanceJournal(self.journal_dir, self.db_path)
        try:
            with self._lock:
                status = self._static_status_locked()
                raw = journal.read_job_bytes(job_ref)
            row = journal.parse_job_bytes(job_ref, raw)
        except (OSError, RuntimeError):
            self.stop_unconfirmed()
            raise
        return status, row, journal

    def _status(self):
        with self._lock:
            available = self._confirm_ready()
            return self._status_payload_locked(operations_available=available and self._accepting())

    def _confirm_ready(self):
        """Ready and still owning this runtime with no maintenance window held; the caller holds ``_lock``.
        Ownership that cannot be confirmed stops the host and answers False; lock observation is pure read."""
        if self._state != "ready":
            return False
        try:
            self.verify()
        except (RunRuntimeOwnershipError, OSError):
            self.app.logger.exception("Restore ownership became unconfirmed; closing admission")
            self._stop_unconfirmed(job_ref=None)
            return False
        return not has_active_maintenance_lock(self.db_path)

    def capture_maintenance_records(self) -> Tuple[List[Dict[str, Any]], MaintenanceReadiness]:
        """Historical UI reads are explicit; unreadable/pending evidence closes its owner.

        Returns the listed records and their readiness; an unfinished record has already been rejected."""
        self.verify()
        with self._journal_gate:
            with self._lock:
                state = self._state
            if state in ("draining", "restoring"):
                raise WorkbenchCommandRejected("maintenance_active", "本软件正在执行恢复，请稍后查询结果。", 503)
            # 纯读不碰维护锁文件（零磁盘写副作用）：写门或活跃维护锁均作临时忙拒绝，不触发 _stop_unconfirmed。
            if self._active_writers > 0 or has_active_maintenance_lock(self.db_path):
                raise MaintenanceWindowError("busy", "数据库正在维护/恢复中，请稍后重试。")
            self._active_captures += 1
        try:
            journal = SystemMaintenanceJournal(self.journal_dir, self.db_path)
            records = journal.collection()
            readiness = journal.readiness_of(records)
            readiness.assert_ready()
        except WorkbenchCommandRejected as exc:
            if exc.code != "maintenance_record_capacity":
                self._stop_unconfirmed(job_ref=None)
            raise
        except (OSError, RuntimeError) as exc:
            self._stop_unconfirmed(job_ref=None)
            raise WorkbenchCommandRejected("maintenance_unconfirmed", JOURNAL_UNREADABLE_READ, 503) from exc
        finally:
            with self._journal_gate:
                self._active_captures -= 1
                if self._active_captures == 0:
                    self._journal_gate.notify_all()
        return records, readiness

    def stop_unconfirmed(self) -> None:
        """A runtime route could not read the maintenance journal: close admission as unconfirmed evidence does in
        ``capture_maintenance_records``; a host already stopped keeps its own state and bound job."""
        self._stop_unconfirmed(job_ref=None)

    def _accepting(self):
        """Ready host, running worker and accepting HTTP lifecycle; the caller holds ``_lock``.

        Never ``status`` while this thread holds the maintenance window: it would report that window as busy.
        """
        return self._state == "ready" and self.runtime.ready and self.gate.status["state"] == "accepting"

    @contextmanager
    def automatic_maintenance(self):
        """Only a due task enters this owner; disabled/not-due reads have no journal scan."""
        self.verify()
        with self._write_journal_gate():
            with self._lock:
                if not self._accepting():
                    raise WorkbenchCommandRejected(
                        "maintenance_active", "本软件已停止维护，请先查询原操作结果并重启。", 503
                    )
            with maintenance_window(self.db_path, logger=self.app.logger, action="automatic_maintenance"):
                try:
                    SystemMaintenanceJournal(self.journal_dir, self.db_path).admission()
                except WorkbenchCommandRejected:
                    self._stop_unconfirmed(job_ref=None)
                    raise
                yield

    def execute_file(self, service: SystemFileWorkspace, *, action, guard, audit, job_ref=None, note=""):
        """Own create/delete uncertainty as well as restore; history is checked at acceptance."""
        self.verify()
        with self._write_journal_gate():
            with self._lock:
                if not self._accepting():
                    raise MaintenanceAdmissionRejected(
                        "maintenance_active", "本软件已停止普通维护，请先查询结果并重启。"
                    )
            marked = [False]
            accepted_job = [None]

            def mark_unconfirmed(job_ref):
                marked[0] = True
                self._mark_unconfirmed(job_ref=job_ref)

            try:
                result = service.execute(
                    action=action,
                    guard=guard,
                    audit=audit,
                    on_accepted=lambda ref: accepted_job.__setitem__(0, ref),
                    on_unconfirmed=mark_unconfirmed,
                    job_ref=job_ref,
                    note=note,
                )
            except MaintenanceWindowError:
                raise
            except WorkbenchCommandRejected as exc:
                if marked[0]:
                    self._shutdown_after_stop()
                elif exc.code in ("maintenance_active", "maintenance_unconfirmed"):
                    self._stop_unconfirmed(job_ref=None)
                raise
            except Exception:
                if accepted_job[0] is not None or marked[0]:
                    self._stop_unconfirmed(job_ref=accepted_job[0])
                raise
            if marked[0]:
                self._shutdown_after_stop()
            return result

    def execute(self, service: SystemFileWorkspace, *, guard, audit, job_ref=None):
        self.verify()
        conn = g.get("db")
        if conn is None or conn.in_transaction:
            raise MaintenanceAdmissionRejected(
                "maintenance_active", "还有没结束的数据库操作，恢复没有执行。请稍后重新点「恢复备份」。"
            )
        row, admitted = self._prepare(service, guard, job_ref=job_ref)
        with closing(admitted.connection):
            try:
                lease = self.gate.maintenance_owner()
                g.pop("services", None)
                close_workbench_request_connection(conn)
                g.pop("db")
                # One drain budget, started before the worker's claim barrier so waiting on it counts too.
                deadline = time.monotonic() + self.timeout
                self.runtime.shutdown(wait=False, timeout=deadline - time.monotonic())
                if not self.runtime.claim_stopped or time.monotonic() > deadline:
                    raise RuntimeError("Restore timed out waiting for worker claim barrier")
                # Request threads cannot wait on the HTTP barrier themselves. This
                # coordinator never borrows Flask context or holds a maintenance lock.
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="restore-drain") as pool:
                    pool.submit(self._drain, lease, deadline).result()
            except Exception:
                self.app.logger.exception(
                    "Restore host drain failed before touching database: job_ref=%s", row["job_ref"]
                )
                return self._record_restore_failure(
                    service.journal,
                    row,
                    state="failed",
                    code="busy",
                    database_origin="unchanged",
                    message="还有没结束的操作或排产任务，恢复没有执行，原数据库没有改动。请重启本软件后再试。",
                    log_message="Restore drain-failure journal write failed: job_ref=%s",
                )
            try:
                return self._restore(lease, service, row, admitted, audit)
            except Exception:
                self.app.logger.exception("Restore host stopped after the restore began: job_ref=%s", row["job_ref"])
                return self._record_restore_failure(
                    service.journal,
                    row,
                    state="recovery_required",
                    code="host_restore_unconfirmed",
                    database_origin="unconfirmed",
                    message="这次恢复没有得到能确认的最终结果，系统已停下。请不要再操作，留好恢复前的保护副本并联系维护人员。",
                    log_message="Restore fallback recovery_required journal write failed: job_ref=%s",
                )

    def _record_restore_failure(
        self,
        journal: SystemMaintenanceJournal,
        row,
        *,
        state: str,
        code: str,
        database_origin: str,
        message: str,
        log_message: str,
    ):
        job_ref = row["job_ref"]
        self._stop_unconfirmed(job_ref=job_ref)
        try:
            row = journal.record(
                row,
                state=state,
                now=wall_clock(self.app)(),
                publish_with=self._publish_restore_result,
                code=code,
                database_origin=database_origin,
                restart_required=True,
                message=message,
            )
            return journal.public(row)
        except OSError as exc:
            self.app.logger.exception(log_message, job_ref)
            raise maintenance_unconfirmed_error(job_ref, host_stopped=True) from exc

    def _publish_restore_result(self, replace_record, updated):
        """Short critical section publishing the terminal journal replace and host state atomically."""
        with self._lock:
            replace_record()
            self._state = "restart_required" if updated["state"] in TERMINAL_STATES else "recovery_required"
            self._job_ref = updated["job_ref"]

    def _set_state(self, state, *, job_ref):
        with self._lock:
            self._state, self._job_ref = state, job_ref

    def verify(self):
        app, runtime, gate = self.app, self.runtime, self.gate
        if (
            gate is not lookup_workbench_request_lifecycle(self.db_path)
            or gate is not app.extensions.get("workbench_request_lifecycle")
            or runtime is not app.extensions.get("workbench_run_runtime")
        ):
            raise RunRuntimeOwnershipError("Restore host ownership/configuration is missing or changed")

    @contextmanager
    def _write_journal_gate(self):
        """写门：先占写槽阻断新纯读捕获，再等在途纯读结束；恢复在排空 HTTP 前释放此门以避免互锁。"""
        with self._journal_gate:
            self._active_writers += 1
        try:
            with self._journal_gate:
                self._journal_gate.wait_for(lambda: self._active_captures == 0)
            yield
        finally:
            with self._journal_gate:
                self._active_writers -= 1
                self._journal_gate.notify_all()

    def audit_restore_result(self, *, action, job_ref, code, state):
        self.verify()
        conn = get_connection(self.db_path)
        try:
            track_workbench_request_connection(conn)
            return audit_backup_operation(conn, self.app.logger, action=action, job_ref=job_ref, code=code, state=state)
        finally:
            close_workbench_request_connection(conn)

    def _prepare(self, service: SystemFileWorkspace, guard, *, job_ref=None):
        bound_job = [None]

        def publish_accepted(replace_record, updated):
            with self._lock:
                self._require_accepting()
                replace_record()
                bound_job[0] = updated["job_ref"]

        def publish_checking(replace_record, updated):
            with self._lock:
                replace_record()
                self._state, self._job_ref = "draining", updated["job_ref"]

        with self._write_journal_gate():
            try:
                return service.accept_restore(
                    guard=guard,
                    check_ready=self._check_ready,
                    publish_accepted=publish_accepted,
                    publish_checking=publish_checking,
                    job_ref=job_ref,
                )
            except MaintenanceWindowError:
                raise
            except WorkbenchCommandRejected as exc:
                if exc.code in ("maintenance_active", "maintenance_unconfirmed"):
                    self._stop_unconfirmed(job_ref=None)
                raise
            except Exception as exc:
                if bound_job[0] is not None:
                    self._stop_unconfirmed(job_ref=bound_job[0])
                    raise maintenance_unconfirmed_error(bound_job[0], host_stopped=True) from exc
                raise
            except BaseException:
                if bound_job[0] is not None:
                    self._mark_unconfirmed(job_ref=bound_job[0])
                raise

    def _require_accepting(self):
        if not self._accepting():
            raise MaintenanceWindowError(
                "busy", "本软件正在停止或另有维护在进行，恢复没有执行，原数据库没有改动。请稍后重新点「恢复备份」。"
            )

    def _check_ready(self):
        with self._lock:
            self._require_accepting()

    def _mark_unconfirmed(self, *, job_ref) -> bool:
        with self._lock:
            if job_ref is None and self._state != "ready":
                return False
            self._state = "recovery_required"
            if job_ref is not None:
                self._job_ref = job_ref
            return True

    def _shutdown_after_stop(self) -> None:
        self.runtime.shutdown(wait=False, timeout=0)
        if has_request_context() or current_frame() is not None:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="restore-stop") as pool:
                pool.submit(self.gate.shutdown, False).result()
        else:
            self.gate.shutdown(wait=False)

    def _stop_unconfirmed(self, *, job_ref):
        if not self._mark_unconfirmed(job_ref=job_ref):
            return
        self._shutdown_after_stop()

    def _drain(self, lease, deadline):
        """Admitted requests, then the worker, wait only what is left of the drain budget ending at ``deadline``."""
        requests_done = lease.drain(wait=True, timeout=deadline - time.monotonic())
        workers_done = self.runtime.join(timeout=deadline - time.monotonic())
        if requests_done is not True or workers_done is not True or time.monotonic() > deadline:
            raise RuntimeError("Restore could not prove closed HTTP responses/connections and joined worker")

    def _restore(self, lease, service: SystemFileWorkspace, row, admitted, audit):
        self._confirm_host(lease)
        lock = RUN_SCHEDULE_LOCK
        if not lock.acquire(blocking=False):
            raise RuntimeError("Original scheduler lock is still held after host drain")
        try:
            self._set_state("restoring", job_ref=row["job_ref"])
            # The host is confirmed right before the result is atomically published with host state.
            return service.finish_restore(
                row,
                admitted,
                audit=audit,
                confirm_host=lambda: self._confirm_host(lease),
                publish_terminal=self._publish_restore_result,
            )
        finally:
            lock.release()
        # The maintenance lease offers no resume: shutdown permanently closes this worker.

    def _confirm_host(self, lease):
        self.verify()
        if lease.drain() is not True:
            raise RuntimeError("Restore HTTP maintenance lease is no longer drained")


def install_workbench_system_restore_host(app, *, runtime):
    """Install only on the owning real factory app, after runtime, before HTTP."""
    existing = app.extensions.get(RESTORE_HOST_EXTENSION)
    if existing is not None:
        if not isinstance(existing, WorkbenchSystemRestoreHost) or existing.runtime is not runtime:
            raise RuntimeError("Restore host already foreign")
        existing.verify()
        if existing.status["state"] != "ready":
            raise RuntimeError("Restore host requires process restart")
        return existing
    if app._got_first_request:
        raise RuntimeError("Install restore host before the first HTTP request")
    controller = WorkbenchSystemRestoreHost(app, runtime)
    install_restore_status_transport(app, controller)
    app.extensions[RESTORE_HOST_EXTENSION] = controller
    return controller


def _cold_recovery_status(job_ref):
    return {
        "state": "recovery_required",
        "restart_required": True,
        "automatic_resume": False,
        "operations_available": False,
        "result_source": "external_maintenance_journal",
        "references": "unconfirmed_do_not_use",
        "job_ref": job_ref,
    }


def make_workbench_system_restore_recovery_app(database_path, journal_dir, logger, *, job_ref):
    """Optional pre-factory WSGI host for pending/corrupt records; no DB access.

    The launcher calls this instead of normal factory/worker initialization when
    the startup journal check raises. It retains its original launcher lock.
    Never remove a record or resume ordinary operation from this application.
    """

    def journal_factory():
        return SystemMaintenanceJournal(journal_dir, database_path)

    fixed_status = _cold_recovery_status(job_ref)

    def status():
        return fixed_status

    def observe_job(reference):
        journal = journal_factory()
        return fixed_status, journal.lookup_job(reference), journal

    return RestoreStatusTransport(
        None,
        journal_factory,
        status,
        status,
        observe_job,
        logger,
    )
