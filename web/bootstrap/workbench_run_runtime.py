"""One explicitly owned resident single-slot host dispatcher; install before requests or maintenance.

The caller retains the launcher locks until shutdown(wait=True) returns True.
Unfinished and failed runs live exclusively in memory; only completed/partial results write SQLite once.
"""

import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Literal, Optional, Tuple
from typing import OrderedDict as OrderedDictType

from core.infrastructure.database import get_connection, is_sqlite_lock
from core.infrastructure.maintenance_lock import MaintenanceWindowError, has_active_maintenance_mutex
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.solve_host import SolveHost
from core.models.enums import RunState
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.system.system_maintenance_service import SystemMaintenanceService
from core.services.workbench.run.jobs import PreparedSolveBundle
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.refs import new_ref
from web.runtime_host import (
    RUN_DISPATCHER_EXTENSION,
    normalize_runtime_db_path,
    restore_host,
    wall_clock,
)

from .workbench_request_lifecycle import lookup_workbench_request_lifecycle
from .workbench_run_runtime_lock import RunRuntimeLockProof, RunRuntimeOwnershipError
from .workbench_run_wake import RunWake

_INSTALL_LOCK = threading.RLock()  # App/DB registration only, never scheduling.
_RUNTIMES: Dict[str, "WorkbenchRunRuntime"] = {}
_EXTENSION = "workbench_run_runtime"
_ENABLED = "WORKBENCH_RUN_JOBS_ENABLED"
_TERMINAL_RING_CAPACITY = 16
_CONSUMED_INPUT_CAPACITY = 256

RuntimePhase = Literal["idle", "preparing", "solving", "persisting", "maintaining"]


@dataclass(frozen=True)
class SlotReservation:
    run_ref: str
    accept_receipt_ref: str
    replayed: bool


@dataclass
class _ActiveSlot:
    run_ref: str
    request_key: str
    accept_receipt_ref: str
    input_ref: str
    bundle: Optional[PreparedSolveBundle] = None
    public_head: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class _TerminalEntry:
    run_ref: str
    request_key: str
    accept_receipt_ref: str
    public_head: Dict[str, Any]


class WorkbenchRunRuntime(RunWake):
    def __init__(self, app):
        self.app = app
        super().__init__(
            normalize_runtime_db_path(app.config["DATABASE_PATH"]),
            lambda path: lookup_workbench_request_lifecycle(path),
        )
        self.proof = None
        self._phase: RuntimePhase = "idle"
        self._slot: Optional[_ActiveSlot] = None
        self._terminal_ring: Deque[_TerminalEntry] = deque(maxlen=_TERMINAL_RING_CAPACITY)
        self._consumed_inputs: OrderedDictType[str, None] = OrderedDict()
        self._claim_stopped = False
        self._thread = None
        # 本运行时唯一的求解进程宿主：worker 经它跑每次排产的 aps-solver，停机先关它打断交付前的在途求解。
        self.solve_host = SolveHost()
        self._reason = "runtime_lock_not_supplied"
        self._publish(False, self._reason)

    @property
    def claim_stopped(self) -> bool:
        with self._condition:
            return self._claim_stopped

    @property
    def status(self) -> Dict[str, Any]:
        with self._condition:
            return {"ready": self._ready, "reason": self._reason, "closed": self._closed, "phase": self._phase}

    def _has_pending_work(self) -> bool:
        return self._phase == "solving" and self._slot is not None and self._slot.bundle is not None

    def _publish(self, enabled: bool, reason: str) -> None:
        self._ready, self._reason = enabled, reason
        self.app.config[_ENABLED] = enabled
        gate = self._lookup_gate(self.db_path) if enabled else None
        writes_enabled = bool(enabled and gate is not None and gate.status["state"] == "accepting")
        self.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = writes_enabled
        self.app.config["WORKBENCH_CALIBRATION_ADOPTION_ENABLED"] = writes_enabled
        self.app.config["WORKBENCH_RUN_RUNTIME_REASON"] = reason
        if enabled:
            self.app.extensions[RUN_DISPATCHER_EXTENSION] = self
        elif self.app.extensions.get(RUN_DISPATCHER_EXTENSION) is self:
            self.app.extensions.pop(RUN_DISPATCHER_EXTENSION)

    def _disable(self, reason: str) -> None:
        with self._condition:
            self._publish(False, reason)
            self._condition.notify_all()
        self.app.logger.error("Workbench run runtime disabled: db=%s reason=%s", self.db_path, reason)

    def _verify(self) -> None:
        if normalize_runtime_db_path(self.app.config["DATABASE_PATH"]) != self.db_path:
            raise RunRuntimeOwnershipError("runtime_database_config_changed")
        if self.proof is None:
            raise RunRuntimeOwnershipError("runtime_lock_not_supplied")

    def _start(self, runtime_lock) -> None:
        if (
            self.app.debug
            and not getattr(sys, "frozen", False)
            and os.environ.get("WERKZEUG_RUN_MAIN", "").strip().lower() != "true"
        ):
            self._disable("debug_reloader_parent")
            return
        try:
            self.proof = RunRuntimeLockProof(self.db_path, runtime_lock)
            self._verify()
            with self._condition:
                self._publish(True, "ready")
            self._thread = threading.Thread(target=self._serve, name="workbench-run-worker", daemon=True)
            self._thread.start()
            self.app.logger.info("Workbench run runtime started: db=%s", self.db_path)
        except Exception as exc:
            if self._thread is not None and self._thread.ident is None:
                self._thread = None
            self._disable(str(exc))
            self.app.logger.exception("Workbench run runtime installation failed: db=%s", self.db_path)

    def admit_prepare(self, request_key: str, input_ref: str) -> SlotReservation:
        """Pure-memory slot & idempotency admission before Phase 1 short reads."""
        with self._condition:
            while self._slot is not None and self._slot.request_key == request_key and self._phase == "preparing":
                self._condition.wait()
            if self._slot is not None and self._slot.request_key == request_key:
                return SlotReservation(self._slot.run_ref, self._slot.accept_receipt_ref, replayed=True)
            for entry in reversed(self._terminal_ring):
                if entry.request_key == request_key:
                    return SlotReservation(entry.run_ref, entry.accept_receipt_ref, replayed=True)
            if (
                not self._ready
                or self._admission_closed
                or self._phase == "maintaining"
                or has_active_maintenance_mutex(self.db_path)
            ):
                raise WorkbenchCommandRejected(
                    "service_unavailable",
                    "系统暂时不能用，可能正在维护，这次操作没有执行。请稍后重试。",
                    503,
                )
            if self._slot is not None:
                raise WorkbenchCommandRejected(
                    "scheduling_busy",
                    "已经有一次排产在跑，请等当前排产结束后再开始下一次。",
                    409,
                    conflicts=[{"code": "scheduling_busy", "active_run_ref": self._slot.run_ref}],
                )
            if input_ref in self._consumed_inputs:
                raise WorkbenchCommandRejected(
                    "input_already_used", "这份检查结果已经开始过排产，请重新检查后再开始下一次。"
                )
            run_ref = new_ref()
            accept_receipt_ref = uuid.uuid4().hex
            self._slot = _ActiveSlot(
                run_ref=run_ref,
                request_key=request_key,
                accept_receipt_ref=accept_receipt_ref,
                input_ref=input_ref,
            )
            self._phase = "preparing"
            return SlotReservation(run_ref, accept_receipt_ref, replayed=False)

    def publish_prepared(self, run_ref: str, bundle: PreparedSolveBundle) -> None:
        """Atomically promote the reserved slot from ``preparing`` to ``solving`` and wake the worker."""
        with self._condition:
            if self._slot is None or self._slot.run_ref != run_ref or self._phase != "preparing":
                raise RuntimeError("Run slot reservation is no longer active")
            if self._closed or self._admission_closed or self._stop.is_set():
                raise WorkbenchCommandRejected(
                    "service_unavailable",
                    "系统正在关闭或维护，这次排产没有开始。请稍后重试。",
                    503,
                )
            self._slot.bundle = bundle
            self._slot.public_head = dict(bundle.public_head)
            if bundle.input_ref in self._consumed_inputs:
                self._consumed_inputs.move_to_end(bundle.input_ref)
            else:
                if len(self._consumed_inputs) >= _CONSUMED_INPUT_CAPACITY:
                    self._consumed_inputs.popitem(last=False)
                self._consumed_inputs[bundle.input_ref] = None
            self._phase = "solving"
            self._condition.notify_all()

    def abort_prepare(self, run_ref: str) -> None:
        """Symmetrically release the ``preparing`` slot if Phase 1 fails before publishing."""
        with self._condition:
            if self._slot is not None and self._slot.run_ref == run_ref and self._phase == "preparing":
                self._slot = None
                self._phase = "idle"
                self._condition.notify_all()

    def is_input_consumed(self, input_ref: str) -> bool:
        with self._condition:
            return input_ref in self._consumed_inputs

    def _active_head_copy_locked(self) -> Optional[Dict[str, Any]]:
        if self._slot is None or self._slot.public_head is None:
            return None
        head = dict(self._slot.public_head)
        if head["state"] == RunState.RUNNING.value:
            progress = self.solve_host.progress_for(self._slot.run_ref)
            if progress is not None:
                head["progress"] = progress
        return head

    def get_memory_run_status(self, run_ref: str) -> Optional[Dict[str, Any]]:
        """Zero-DB status lookup from the active slot or 16-entry terminal ring."""
        with self._condition:
            if self._slot is not None and self._slot.run_ref == run_ref and self._slot.public_head is not None:
                return self._active_head_copy_locked()
            for entry in reversed(self._terminal_ring):
                if entry.run_ref == run_ref:
                    return dict(entry.public_head)
            return None

    def session_runs(self) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Return ``(active_run, recent_failures)`` for the RunHistory top banner without touching SQLite."""
        with self._condition:
            active = self._active_head_copy_locked()
            failures = [
                dict(entry.public_head)
                for entry in reversed(self._terminal_ring)
                if entry.public_head["state"] in (RunState.FAILED.value, RunState.INTERRUPTED.value)
            ]
            return active, failures

    def _execute_active_slot(self) -> None:
        with self._condition:
            slot = self._slot
            if slot is None or slot.bundle is None or self._phase != "solving":
                return
            bundle = slot.bundle
            run_ref = slot.run_ref
            request_key = slot.request_key
            accept_receipt_ref = slot.accept_receipt_ref

        def _on_started(started_at: str) -> None:
            with self._condition:
                if self._slot is not None and self._slot.run_ref == run_ref and self._slot.public_head is not None:
                    self._slot.public_head = {
                        **self._slot.public_head,
                        "state": RunState.RUNNING.value,
                        "started_at": started_at,
                    }

        def _on_persisting() -> None:
            with self._condition:
                if self._slot is not None and self._slot.run_ref == run_ref:
                    self._phase = "persisting"

        try:
            self._verify()
        except RunRuntimeOwnershipError as exc:
            self.app.logger.exception("Workbench run runtime ownership check failed: run_ref=%s", run_ref)
            self._disable(str(exc))
            now_text = wall_clock(self.app)().isoformat(timespec="microseconds")
            error = {
                "code": "candidate_computation_failed",
                "message": "本次候选计算失败。请联系维护人员，再重新做排产检查。",
            }
            fallback_head = {
                **bundle.public_head,
                "state": RunState.FAILED.value,
                "candidates": [],
                "result_persisted": False,
                "finished_at": now_text,
                "receipt_ref": None,
                "error": error,
            }
            with self._condition:
                self._terminal_ring.append(_TerminalEntry(run_ref, request_key, accept_receipt_ref, fallback_head))
                self._slot = None
                self._phase = "idle"
                self._condition.notify_all()
            self.app.logger.warning(
                "排产未产出结果：状态=%s 编号=%s 原因码=%s 说明=%s 批次数=%d 用时=%.1fs",
                RunState.FAILED.value,
                run_ref,
                error["code"],
                error["message"],
                len(bundle.public_head["scope_summary"]["batches"]),
                0.0,
            )
            return

        worker = WorkbenchRunWorker(self.db_path, clock=wall_clock(self.app), solve_host=self.solve_host)
        outcome = worker.execute_bundle(bundle, on_started=_on_started, on_persisting=_on_persisting)

        with self._condition:
            self._terminal_ring.append(_TerminalEntry(run_ref, request_key, accept_receipt_ref, outcome.public_head))
            self._slot = None
            self._phase = "idle"
            self._condition.notify_all()

        if not outcome.result_persisted:
            err = outcome.error or {"code": "candidate_computation_failed", "message": "排产未产出可用候选。"}
            self.app.logger.warning(
                "排产未产出结果：状态=%s 编号=%s 原因码=%s 说明=%s 批次数=%d 用时=%.1fs",
                outcome.state,
                outcome.run_ref,
                err["code"],
                err["message"],
                outcome.batch_count,
                outcome.elapsed_s,
            )

    @contextmanager
    def _idle_maintenance_window(self, owner, gate):
        with owner.automatic_maintenance():
            current_gate = gate.status
            if current_gate["active"] or current_gate["state"] != "accepting":
                raise WorkbenchCommandRejected("maintenance_deferred", "有活跃操作正在处理，自动维护延后执行。", 503)
            with self._condition:
                if self._slot is not None:
                    raise WorkbenchCommandRejected("maintenance_deferred", "有活跃排产任务，自动维护延后执行。", 503)
            yield

    def _run_idle_maintenance(self) -> None:
        with self._condition:
            if self._closed or self._phase != "idle" or self._slot is not None:
                return
            gate, _ = self._poll_idle_maintenance(consume=True)
            if gate is None:
                return
            self._phase = "maintaining"
        try:
            if has_active_maintenance_mutex(self.db_path):
                self.request_maintenance_check()
                return
            self._verify()
            owner = restore_host(self.app)
            if owner is None or owner.static_status()["state"] != "ready":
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
        finally:
            with self._condition:
                if self._phase == "maintaining":
                    self._phase = "idle"
                self._condition.notify_all()

    def _serve(self) -> None:
        try:
            with self._listen() as current_gate:
                while not self._stop.is_set():
                    action = self._wait_for_next_work(current_gate)
                    if action == "stop":
                        break
                    if action == "run":
                        self._execute_active_slot()
                    elif action == "maintenance" and not self._stop.is_set():
                        self._run_idle_maintenance()
        finally:
            with self._condition:
                self._publish(False, self._reason if not self._ready else "runtime_worker_stopped")
                self._condition.notify_all()

    def _unregister(self) -> None:
        with _INSTALL_LOCK:
            if _RUNTIMES.get(self.db_path) is self:
                _RUNTIMES.pop(self.db_path)

    def join(self, timeout=None) -> bool:
        """Wait for a stopping worker thread."""
        if timeout is not None and timeout < 0:
            return False
        thread = self._thread
        if thread is not None and (timeout is None or timeout > 0):
            if thread is threading.current_thread():
                raise RuntimeError("Workbench worker cannot join itself")
            thread.join(timeout)
        if thread is not None and thread.is_alive():
            return False
        self._unregister()
        return True

    def shutdown(self, wait=True, timeout=None) -> bool:
        """Close admission and solve_host, wait for any in-flight Phase 1 prepare, and optionally join the worker."""
        end = None if timeout is None else time.monotonic() + timeout
        if timeout is not None and timeout < 0:
            return False
        with self._condition:
            self._closed = True
            self._admission_closed = True
            self._publish(False, "runtime_shutdown")
            self._stop.set()
            self._condition.notify_all()
        self.solve_host.close()
        with self._condition:
            while self._phase == "preparing":
                remaining = None if end is None else end - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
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
    """Install after schema setup, before API/maintenance opens. Idempotent on one live app; closed apps never restart."""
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
