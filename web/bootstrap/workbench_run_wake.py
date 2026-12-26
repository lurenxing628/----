"""Signals for a single dispatcher. All pending work belongs to the same condition."""

import threading
import time
from contextlib import contextmanager

from core.infrastructure.maintenance_lock import (
    has_active_maintenance_mutex,
    register_maintenance_exit_listener,
)
from core.services.system.system_maintenance_service import SystemMaintenanceService


class RunWake:
    def __init__(self, db_path, lookup_gate):
        self.db_path = db_path
        self._lookup_gate = lookup_gate
        self._condition = threading.Condition()
        self._wake_pending = False
        self._maintenance_requested_at = None
        self._claim_closed = False
        self._stop = threading.Event()
        self._closed = False
        self._ready = False

    @property
    def ready(self):
        with self._condition:
            return self._ready

    def wake(self) -> None:
        """Coalesced wakeup telling the worker to scan SQLite for queued runs; never raises."""
        with self._condition:
            if not self._ready or self._closed or self._stop.is_set() or self._claim_closed:
                return
            self._wake_pending = True
            self._condition.notify()

    def close_claim_admission(self) -> None:
        """Synchronously close new run claims before restore host drains (never blocks on _claim_lock)."""
        with self._condition:
            self._claim_closed = True
            self._wake_pending = False
            self._condition.notify_all()

    def _defer_wake(self) -> bool:
        with self._condition:
            if not self._closed and not self._stop.is_set() and not self._claim_closed:
                self._wake_pending = True
        return False

    def request_maintenance_check(self) -> None:
        """Called after a response closes or when idle maintenance defers; coalesce activity on the existing worker."""
        with self._condition:
            if self._ready and not self._closed and not self._stop.is_set() and self._maintenance_requested_at is None:
                self._maintenance_requested_at = time.monotonic()
                self._condition.notify()

    def _on_maintenance_exit(self) -> None:
        with self._condition:
            if self._closed or self._stop.is_set():
                return
            if (self._wake_pending and not self._claim_closed) or self._maintenance_requested_at is not None:
                self._condition.notify()

    def _on_request_gate_idle(self) -> None:
        with self._condition:
            if self._maintenance_requested_at is not None and not self._closed and not self._stop.is_set():
                self._condition.notify()

    @contextmanager
    def _listen(self):
        gate = None
        unregister_idle = None

        def current_gate():
            nonlocal gate, unregister_idle
            current = self._lookup_gate(self.db_path)
            if current is not gate:
                if unregister_idle is not None:
                    unregister_idle()
                    unregister_idle = None
                gate = current
                if gate is not None:
                    unregister_idle = gate.register_idle_hook(self._on_request_gate_idle)
            return gate

        unregister_exit = register_maintenance_exit_listener(self.db_path, self._on_maintenance_exit)
        try:
            yield current_gate
        finally:
            unregister_exit()
            if unregister_idle is not None:
                unregister_idle()

    def _poll_idle_maintenance(self, *, consume: bool, gate=None):
        requested = self._maintenance_requested_at
        if requested is None:
            return None, None
        remaining = SystemMaintenanceService.CHECK_THROTTLE_SECONDS - (time.monotonic() - requested)
        if remaining > 0:
            return None, remaining
        if has_active_maintenance_mutex(self.db_path):
            return None, None
        if consume:
            gate = self._lookup_gate(self.db_path)
        status = gate.status if gate is not None else None
        if status is None or status["state"] != "accepting":
            if not consume:
                self._maintenance_requested_at = None
            return None, None
        if status["active"] > 0:
            return None, None
        if consume:
            self._maintenance_requested_at = None
        return gate, None

    def _claim_idle_maintenance_gate(self):
        with self._condition:
            if self._closed or self._wake_pending:
                return None
            gate, _ = self._poll_idle_maintenance(consume=True)
            return gate

    def _wait_for_next_work(self, current_gate) -> str:
        """Event-driven 0Hz sleep: returns ``'run'``, ``'maintenance'``, or ``'stop'``."""
        while not self._stop.is_set():
            gate = current_gate()
            with self._condition:
                if self._stop.is_set():
                    return "stop"
                if self._wake_pending and not self._claim_closed:
                    if has_active_maintenance_mutex(self.db_path):
                        self._condition.wait()
                        continue
                    self._wake_pending = False
                    return "run"
                ready_gate, timeout = self._poll_idle_maintenance(consume=False, gate=gate)
                if ready_gate is not None:
                    return "maintenance"
                self._condition.wait(timeout=timeout)
        return "stop"
