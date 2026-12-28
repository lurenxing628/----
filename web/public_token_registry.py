"""In-process bounded LRU preview registry without wall-clock TTL."""

from __future__ import annotations

import hashlib
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional
from typing import OrderedDict as OrderedDictType

from flask import Flask

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from web.runtime_host import REQUEST_LIFECYCLE_EXTENSION

if TYPE_CHECKING:
    from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle

_EXTENSION_KEY = "aps_preview_registry"
_MOUNT_LOCK = threading.Lock()
_TOKEN_BYTES = 24

PUBLIC_TOKEN_LENGTH = (_TOKEN_BYTES * 4) // 3
MAX_PREVIEW_SLOTS = 128


@dataclass(frozen=True)
class PreviewRecord:
    scope: str
    target_identity: Any
    normalized_input: Any
    preview_output_digest: str


def preview_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest of a canonical JSON preview payload."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class PreviewRegistry:
    """Bounded ``OrderedDict`` LRU registry for opaque preview handles, cleared and sealed on lifecycle drain."""

    def __init__(self, max_slots: int = MAX_PREVIEW_SLOTS) -> None:
        self._lock = threading.RLock()
        self._max_slots = max_slots
        self._sealed = False
        self._tokens: OrderedDictType[str, PreviewRecord] = OrderedDict()

    def register(self, record: PreviewRecord) -> str:
        with self._lock:
            if self._sealed:
                raise WorkbenchCommandRejected("maintenance_active", "系统正在恢复或关闭，请重启后再操作。", 503)
            for _ in range(16):
                token = secrets.token_urlsafe(_TOKEN_BYTES)
                if token not in self._tokens:
                    break
            else:
                raise RuntimeError("无法生成唯一预检编号。")
            if len(self._tokens) >= self._max_slots:
                self._tokens.popitem(last=False)
            self._tokens[token] = record
            return token

    def resolve(
        self,
        scope: str,
        token: Any,
        *,
        stale_message: str,
        mismatch_message: Optional[str] = None,
    ) -> PreviewRecord:
        if type(token) is not str or not token:
            raise WorkbenchCommandRejected("stale_write", stale_message)
        with self._lock:
            record = self._tokens.get(token)
            if record is None:
                raise WorkbenchCommandRejected("stale_write", stale_message)
            if record.scope != scope:
                raise WorkbenchCommandRejected("stale_write", mismatch_message or stale_message)
            self._tokens.move_to_end(token)
            return record

    def seal_and_clear(self) -> None:
        """Permanently seal against future registrations and drop all preview records on lifecycle drain."""
        with self._lock:
            self._sealed = True
            self._tokens.clear()


def get_preview_registry(app: Flask) -> PreviewRegistry:
    """Return the app's single ``PreviewRegistry``, wiring lifecycle drain sealing once."""
    registry = app.extensions.get(_EXTENSION_KEY)
    if registry is not None:
        return registry
    created = False
    with _MOUNT_LOCK:
        registry = app.extensions.get(_EXTENSION_KEY)
        if registry is None:
            registry = PreviewRegistry()
            app.extensions[_EXTENSION_KEY] = registry
            created = True
    if created:
        gate: Optional[WorkbenchRequestLifecycle] = app.extensions.get(REQUEST_LIFECYCLE_EXTENSION)
        if gate is not None:
            gate.register_drain_hook(registry.seal_and_clear)
    return registry


__all__ = [
    "MAX_PREVIEW_SLOTS",
    "PUBLIC_TOKEN_LENGTH",
    "PreviewRecord",
    "PreviewRegistry",
    "get_preview_registry",
    "preview_digest",
]
