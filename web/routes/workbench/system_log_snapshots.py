"""Keep an immutable, bounded log window for paging and its exact export."""

import time
from dataclasses import dataclass
from threading import RLock

from flask import current_app

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.shared.strict_json import canonical_json

from .read_context import drop_read_snapshot, issue_read_facts, rebind_read_facts, text_fact

_EXTENSION = "workbench_system_log_snapshots_v1"
_TTL_SECONDS = 900
_MAX_WINDOWS = 32
_MAX_BYTES = 64 * 1024 * 1024
_LOCK = RLock()


@dataclass(frozen=True)
class _LogWindow:
    """A window outlives the request that retained it, so it keeps its own fixed sequences."""

    facts: tuple
    rows: tuple
    sources: tuple
    expires_at: float
    size_bytes: int


def _drop_window(windows, token):
    del windows[token]
    drop_read_snapshot(token)


def _windows():
    windows = current_app.extensions.setdefault(_EXTENSION, {})
    now = time.monotonic()
    for token in list(windows):
        if windows[token].expires_at <= now:
            _drop_window(windows, token)
    return windows


def retain_log_snapshot(scope, rows, sources, *, as_of):
    # One UTF-8 encoding of the canonical document both measures the byte budget and feeds the digest.
    encoded = canonical_json({"rows": rows, "sources": sources}).encode("utf-8")
    size = len(encoded)
    if size > _MAX_BYTES:
        raise WorkbenchCommandRejected(
            "snapshot_capacity_exceeded", "这段日志超过暂存容量，请缩小筛选范围后重新查询。", 503
        )
    facts = text_fact(encoded)
    with _LOCK:
        # Issue after expiry and under the window lock, so no eviction releases a reused token before its window is kept.
        windows = _windows()
        snapshot = issue_read_facts(scope, facts, as_of=as_of)
        if snapshot["snapshot_ref"] not in windows:
            while windows and (
                len(windows) >= _MAX_WINDOWS or sum(item.size_bytes for item in windows.values()) + size > _MAX_BYTES
            ):
                _drop_window(windows, min(windows, key=lambda token: windows[token].expires_at))
            # The byte budget counts the retained rows by their canonical size; only their digest is bound.
            windows[snapshot["snapshot_ref"]] = _LogWindow(
                facts, tuple(rows), tuple(sources), time.monotonic() + _TTL_SECONDS, size
            )
    return snapshot


def resolve_log_snapshot(scope, token):
    with _LOCK:
        window = _windows().get(token)
        if window is None:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    snapshot = rebind_read_facts(scope, window.facts, token)
    return window.rows, window.sources, snapshot
