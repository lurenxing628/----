"""One explicitly owned host dispatcher; install before requests or maintenance.

The caller retains the launcher locks until shutdown(wait=True) returns True.
This module never creates/migrates a database and never uses Flask's g.db.
"""

import os
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from typing import Optional

from core.infrastructure.database import get_connection
from core.infrastructure.maintenance_lock import MaintenanceWindowError
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.solve_host import SolveHost
from core.models.enums import RUN_TERMINAL_STATES, RunState
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.system.system_maintenance_service import SystemMaintenanceService
from core.services.workbench.run.worker_claim import RunClaimBusy, is_sqlite_lock
from core.services.workbench.run.worker_recovery import recover_unfinished_runs
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from web.runtime_host import (
    RUN_DISPATCHER_EXTENSION,
    normalize_runtime_db_path,
    restore_host,
    wall_clock,
)

from .workbench_request_lifecycle import lookup_workbench_request_lifecycle
from .workbench_run_runtime_lock import RunRuntimeLockProof, RunRuntimeOwnershipError

_INSTALL_LOCK = threading.RLock()  # App/DB registration only, never scheduling.
_RUNTIMES = {}
_EXTENSION = "workbench_run_runtime"
_ENABLED = "WORKBENCH_RUN_JOBS_ENABLED"


class WorkbenchRunRuntime:
    def __init__(self, app):
        self.app = app
        self.db_path = normalize_runtime_db_path(app.config["DATABASE_PATH"])
        self.proof = None
        self.recovery = None
        self._condition = threading.Condition()
        # Shutdown against one claim transaction; taken after RUN_SCHEDULE_LOCK and before _condition.
        self._claim_lock = threading.Lock()
        self._wake_pending = False
        self._maintenance_requested_at = None
        self._stop = threading.Event()
        self._thread = None
        # 本运行时唯一的求解进程宿主：worker 经它跑每次排产的 aps-solver，停机先关它打断交付前的在途求解。
        self.solve_host = SolveHost()
        self._closed = False
        self._claim_stopped = False
        self._ready = False
        self._reason = "runtime_lock_not_supplied"
        self._publish(False, self._reason)

    @property
    def ready(self):
        with self._condition:
            return self._ready

    @property
    def claim_stopped(self):
        with self._condition:
            return self._claim_stopped

    @property
    def status(self):
        with self._condition:
            return {"ready": self._ready, "reason": self._reason, "closed": self._closed, "recovery": self.recovery}

    def _publish(self, enabled, reason):
        self._ready, self._reason = enabled, reason
        self.app.config[_ENABLED] = enabled
        gate = lookup_workbench_request_lifecycle(self.db_path) if enabled else None
        writes_enabled = bool(enabled and gate is not None and gate.status["state"] == "accepting")
        self.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = writes_enabled
        self.app.config["WORKBENCH_CALIBRATION_ADOPTION_ENABLED"] = writes_enabled
        self.app.config["WORKBENCH_RUN_RUNTIME_REASON"] = reason
        if enabled:
            self.app.extensions[RUN_DISPATCHER_EXTENSION] = self
        elif self.app.extensions.get(RUN_DISPATCHER_EXTENSION) is self:
            self.app.extensions.pop(RUN_DISPATCHER_EXTENSION)

    def _disable(self, reason):
        with self._condition:
            self._wake_pending = False
            self._publish(False, reason)
        self.app.logger.error("Workbench run runtime disabled: db=%s reason=%s", self.db_path, reason)

    def _verify(self):
        if normalize_runtime_db_path(self.app.config["DATABASE_PATH"]) != self.db_path:
            raise RunRuntimeOwnershipError("runtime_database_config_changed")
        if self.proof is None:
            raise RunRuntimeOwnershipError("runtime_lock_not_supplied")

    def _recover(self, run_ref=None):
        """Returns only after every unfinished run in scope was settled terminal; anything else raises."""
        self._verify()
        with closing(get_connection(self.db_path)) as conn:
            result = recover_unfinished_runs(conn, clock=wall_clock(self.app), run_ref=run_ref)
        self.recovery = result
        self._verify()
        if result["scheduling_busy"]:
            raise RunRuntimeOwnershipError("recovery_scheduling_busy")

    def _start(self, runtime_lock):
        if (
            self.app.debug
            and not getattr(sys, "frozen", False)
            and os.environ.get("WERKZEUG_RUN_MAIN", "").strip().lower() != "true"
        ):
            self._disable("debug_reloader_parent")
            return
        try:
            self.proof = RunRuntimeLockProof(self.db_path, runtime_lock)
            self._recover()
            with self._condition:
                self._wake_pending = True
                self._publish(True, "ready")
            self._thread = threading.Thread(target=self._serve, name="workbench-run-worker", daemon=True)
            self._thread.start()
            self.app.logger.info(
                "Workbench run recovery complete; dispatcher enabled: db=%s recovery=%s", self.db_path, self.recovery
            )
        except Exception as exc:
            if self._thread is not None and self._thread.ident is None:
                self._thread = None
            self._disable(str(exc))
            self.app.logger.exception("Workbench run runtime installation failed: db=%s", self.db_path)

    def wake(self) -> None:
        """Coalesced wakeup telling the worker to scan SQLite for queued runs; never raises."""
        with self._condition:
            if not self._ready or self._closed or self._stop.is_set():
                return
            self._wake_pending = True
            self._condition.notify()

    def _next_queued_run(self) -> Optional[str]:
        with closing(get_connection(self.db_path)) as conn:
            return WorkbenchRunRepository(conn).next_queued()

    def _schedule_lock_free(self):
        """Wait without a connection until the scheduler lock is free; False once stopping.

        The worker owns the original non-reentrant lock, so this opportunity probe is released at once.
        """
        lock = RUN_SCHEDULE_LOCK
        while not self._stop.is_set():
            if lock.acquire(timeout=0.1):
                lock.release()
                break
        return not self._stop.is_set()

    @contextmanager
    def _admit_claim(self):
        """Held across the worker's claim transaction: False once stopping, and shutdown waits for a running claim."""
        with self._claim_lock:
            yield not self._stop.is_set()

    def _claimable(self, conn, run_ref):
        """A fresh connection's read decides each retry round after a busy claim: queued proves no earlier busy
        claim committed, so the claim may run again; a terminal run is done; any other state stops dispatch for
        reconciliation."""
        from core.services.workbench.run.jobs import read_run_head

        row = read_run_head(conn, run_ref)
        if row["state"] == RunState.QUEUED.value:
            return True
        if row["state"] not in RUN_TERMINAL_STATES:
            self._disable("awaiting_reconciliation: " + run_ref)
            self._stop.set()
        return False

    def _execute(self, run_ref):
        from core.services.workbench.run.worker import WorkbenchRunWorker

        claim_failures = 0
        while self._schedule_lock_free():
            self._verify()
            with closing(get_connection(self.db_path)) as conn:
                if claim_failures > 0 and not self._claimable(conn, run_ref):
                    return
                worker = WorkbenchRunWorker(conn, clock=wall_clock(self.app), solve_host=self.solve_host)
                try:
                    existing = worker.execute(run_ref, admit_claim=self._admit_claim())
                    if existing is not None:
                        if existing["state"] not in RUN_TERMINAL_STATES:
                            self._disable("awaiting_reconciliation: " + run_ref)
                            self._stop.set()
                        elif existing["state"] == RunState.FAILED.value and "error" in existing:
                            self.app.logger.info(
                                "Workbench run failed with deterministic business rejection: run_ref=%s code=%s",
                                run_ref,
                                existing["error"]["code"],
                            )
                    return
                except RunClaimBusy:
                    claim_failures += 1
                    if claim_failures >= 3:
                        raise
                except WorkbenchCommandRejected as exc:
                    if exc.code != "scheduling_busy":
                        raise
                    continue
            # Only an unstarted busy claim gets here, its connection closed before waiting; compute and result
            # uncertainty still takes _run_one's reconciliation path.
            self.app.logger.warning(
                "Workbench run claim busy; a fresh read decides the retry: run_ref=%s attempt=%s",
                run_ref,
                claim_failures + 1,
            )
            if self._stop.wait(0.1 * claim_failures):
                return

    def _run_one(self, run_ref):
        from core.services.workbench.run.jobs import read_run_head

        try:
            self._execute(run_ref)
        except Exception:
            self.app.logger.exception(
                "Workbench run worker failed; reconcile original run_ref=%s db=%s", run_ref, self.db_path
            )
            try:
                # New connection, never retry compute after an uncertain COMMIT.
                # Do not reconcile other legitimately queued runs after a failure
                # that the worker has already durably recorded.
                self._verify()
                with closing(get_connection(self.db_path)) as conn:
                    state = read_run_head(conn, run_ref)
                if state["state"] in RUN_TERMINAL_STATES:
                    return
                self._recover(run_ref)
            except Exception as exc:
                self._disable(str(exc))
                self.app.logger.exception(
                    "Workbench run reconciliation failed: run_ref=%s db=%s", run_ref, self.db_path
                )
                self._stop.set()

    def request_maintenance_check(self) -> None:
        """Called after a response closes or when idle maintenance defers; coalesce activity on the existing worker."""
        with self._condition:
            if self._ready and not self._closed and not self._stop.is_set() and self._maintenance_requested_at is None:
                self._maintenance_requested_at = time.monotonic()

    def _claim_idle_maintenance_gate(self):
        with self._condition:
            requested = self._maintenance_requested_at
            if (
                requested is None
                or self._closed
                or self._wake_pending
                or time.monotonic() - requested < SystemMaintenanceService.CHECK_THROTTLE_SECONDS
            ):
                return None
            gate = lookup_workbench_request_lifecycle(self.db_path)
            if gate is None:
                return None
            gate_status = gate.status
            if gate_status["active"] or gate_status["state"] != "accepting":
                return None
            self._maintenance_requested_at = None
            return gate

    @contextmanager
    def _idle_maintenance_window(self, owner, gate):
        with owner.automatic_maintenance():
            current_gate = gate.status
            if current_gate["active"] or current_gate["state"] != "accepting":
                raise WorkbenchCommandRejected("maintenance_deferred", "有活跃请求正在处理，自动维护延后执行。", 503)
            if self._next_queued_run() is not None:
                raise WorkbenchCommandRejected("maintenance_deferred", "排产队列非空，自动维护延后执行。", 503)
            yield

    def _run_idle_maintenance(self):
        gate = self._claim_idle_maintenance_gate()
        if gate is None:
            return
        try:
            if self._next_queued_run() is not None:
                self.request_maintenance_check()
                return
            self._verify()
            owner = restore_host(self.app)
            if owner is None:
                return
            with closing(get_connection(self.db_path)) as conn:
                SystemMaintenanceService.run_if_due(
                    conn,
                    db_path=self.db_path,
                    backup_dir=self.app.config["BACKUP_DIR"],
                    backup_keep_days_default=self.app.config["BACKUP_KEEP_DAYS"],
                    logger=self.app.logger,
                    op_logger=OperationLogger(conn, logger=self.app.logger),
                    admission_window=lambda: self._idle_maintenance_window(owner, gate),
                )
        except MaintenanceWindowError as exc:
            self.request_maintenance_check()
            self.app.logger.info("Automatic maintenance deferred due to active maintenance window: %s", exc)
        except WorkbenchCommandRejected as exc:
            if exc.code == "maintenance_deferred":
                self.request_maintenance_check()
            self.app.logger.info("Automatic maintenance deferred: %s", exc)
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock(exc):
                self.request_maintenance_check()
                self.app.logger.info("Automatic maintenance deferred due to transient SQLite lock: %s", exc)
            else:
                self.app.logger.exception("Automatic maintenance failed")
        except Exception:
            self.app.logger.exception("Automatic maintenance failed")

    def _serve(self):
        try:
            while not self._stop.is_set():
                with self._condition:
                    if not self._wake_pending:
                        self._condition.wait(timeout=0.1)
                    if self._stop.is_set():
                        break
                    woke = self._wake_pending
                    if woke:
                        self._wake_pending = False
                if woke:
                    queue_lock_retries = 0
                    while not self._stop.is_set():
                        try:
                            run_ref = self._next_queued_run()
                        except sqlite3.OperationalError as exc:
                            if not is_sqlite_lock(exc):
                                self._disable("queue_read_failed: " + str(exc))
                                self._stop.set()
                                self.app.logger.exception("Workbench run queue lookup failed: db=%s", self.db_path)
                                break
                            queue_lock_retries += 1
                            backoff = min(0.5, 0.1 * queue_lock_retries)
                            self.app.logger.warning(
                                "Workbench run queue lookup busy; retrying after %.1fs: db=%s attempt=%s",
                                backoff,
                                self.db_path,
                                queue_lock_retries,
                            )
                            if self._stop.wait(backoff):
                                break
                            continue
                        except (sqlite3.Error, OSError) as exc:
                            self._disable("queue_read_failed: " + str(exc))
                            self._stop.set()
                            self.app.logger.exception("Workbench run queue lookup failed: db=%s", self.db_path)
                            break
                        queue_lock_retries = 0
                        if run_ref is None:
                            break
                        self._run_one(run_ref)
                if not self._stop.is_set():
                    self._run_idle_maintenance()
        finally:
            with self._condition:
                self._wake_pending = False
                self._publish(False, self._reason if not self._ready else "runtime_worker_stopped")
                self._condition.notify_all()

    def _unregister(self):
        with _INSTALL_LOCK:
            if _RUNTIMES.get(self.db_path) is self:
                _RUNTIMES.pop(self.db_path)

    def join(self, timeout=None) -> bool:
        """Wait for a stopping worker thread to exit without re-publishing shutdown or retaking ``_claim_lock``."""
        if timeout is not None and timeout < 0:
            return False
        thread = self._thread
        if thread is not None and (timeout is None or timeout > 0):
            if thread is threading.current_thread():
                raise RuntimeError("Workbench worker cannot join itself")
            if timeout is None:
                thread.join()
            else:
                thread.join(timeout)
        finished = thread is None or not thread.is_alive()
        if finished:
            self._unregister()
        return finished

    def shutdown(self, wait=True, timeout=None):
        """Stop admission, interrupt a solve not yet delivered, finish an executing worker; True permits lock release.

        Closing the solve host first makes a claimed run whose solve is not yet delivered settle ``interrupted`` under the
        worker's scheduler lock; a delivered result still gets persisted. Waits only for a claim transaction already
        running; once ``claim_stopped`` is True no queued run can be claimed. Queued, unclaimed work stays durable for
        next startup reconciliation. Call from the server/lifecycle thread, never from the worker itself.
        """
        with self._condition:
            self._closed = True
            self._publish(False, "runtime_shutdown")
            self._stop.set()
            self._condition.notify_all()
        self.solve_host.close()
        if timeout is None:
            self._claim_lock.acquire()
            end = None
        elif timeout < 0:
            return False
        else:
            end = time.monotonic() + timeout
            if not self._claim_lock.acquire(timeout=max(0.0, end - time.monotonic())):
                return False
        self._claim_lock.release()
        with self._condition:
            self._claim_stopped = True
        return self.join(timeout=(None if end is None else max(0.0, end - time.monotonic())) if wait else 0.0)


def stop_workbench_runs_for_database(db_path):
    """Exit-backup guard; no database connection or lifecycle initialization."""
    key = normalize_runtime_db_path(db_path)
    with _INSTALL_LOCK:
        if not key and _RUNTIMES:
            raise RuntimeError("Cannot associate exit backup with a managed database")
        runtime = _RUNTIMES.get(key)
    return runtime is None or runtime.shutdown(wait=True)


def install_workbench_run_runtime(app, *, runtime_lock):
    """Install after schema setup, before any API/automatic maintenance is opened.

    Pass acquire_runtime_lock(..., db_path=DATABASE_PATH)'s original payload.
    Same live app install is idempotent; a second app must not borrow a dispatcher,
    even during shutdown.
    A closed app cannot be restarted; create a new app explicitly after joining.
    """
    with _INSTALL_LOCK:
        runtime = app.extensions.get(_EXTENSION)
        if runtime is not None:
            if not isinstance(runtime, WorkbenchRunRuntime) or runtime._closed:
                raise RuntimeError("Workbench runtime already closed or foreign")
            if runtime.db_path != normalize_runtime_db_path(app.config["DATABASE_PATH"]):
                raise RuntimeError("Workbench runtime database changed")
            if runtime.proof is not None:
                if not runtime.proof.matches(runtime.db_path, runtime_lock):
                    raise RuntimeError("Workbench runtime reinstall ownership differs")
                try:
                    runtime._verify()
                except Exception:
                    runtime._disable("runtime_ownership_lost")
                    raise
                return runtime
        else:
            if RUN_DISPATCHER_EXTENSION in app.extensions:
                app.config[_ENABLED] = False
                raise RuntimeError("Workbench dispatcher already installed outside managed runtime")
            runtime = WorkbenchRunRuntime(app)
            app.extensions[_EXTENSION] = runtime
        existing = _RUNTIMES.get(runtime.db_path)
        if existing is not None and existing is not runtime:
            runtime._disable("runtime_database_already_registered")
            raise RuntimeError("Workbench database already has a managed runtime")
        _RUNTIMES[runtime.db_path] = runtime
        runtime._start(runtime_lock)
        if runtime._thread is None:
            _RUNTIMES.pop(runtime.db_path)
        return runtime
