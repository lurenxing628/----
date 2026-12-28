"""Keep an immutable, bounded LRU log window for paging and its exact export."""

import secrets
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from typing import Any, Dict, Mapping, Tuple, Union
from typing import OrderedDict as OrderedDictType

from flask import current_app

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.shared.strict_json import canonical_json

_EXTENSION = "workbench_system_log_snapshots_v1"
_MAX_WINDOWS = 32
_MAX_BYTES = 64 * 1024 * 1024
_LOCK = RLock()


@dataclass(frozen=True)
class _LogWindow:
    """A window outlives the request that retained it, so it keeps its own fixed sequences and as_of."""

    scope_text: str
    as_of: str
    rows: Tuple[Any, ...]
    sources: Tuple[Any, ...]
    size_bytes: int


def _windows() -> OrderedDictType[str, _LogWindow]:
    return current_app.extensions.setdefault(_EXTENSION, OrderedDict())


def retain_log_snapshot(
    scope: Mapping[str, Any],
    rows,
    sources,
    *,
    as_of: Union[datetime, str],
) -> Dict[str, str]:
    encoded = canonical_json({"rows": rows, "sources": sources}).encode("utf-8")
    size = len(encoded)
    if size > _MAX_BYTES:
        raise WorkbenchCommandRejected(
            "snapshot_capacity_exceeded", "这段日志超过暂存容量，请缩小筛选范围后重新查询。", 503
        )
    scope_text = content_text(scope)
    as_of_text = as_of if isinstance(as_of, str) else as_of.isoformat(timespec="seconds")
    with _LOCK:
        windows = _windows()
        while windows and (
            len(windows) >= _MAX_WINDOWS or sum(item.size_bytes for item in windows.values()) + size > _MAX_BYTES
        ):
            windows.popitem(last=False)
        token = secrets.token_urlsafe(24)
        while token in windows:
            token = secrets.token_urlsafe(24)
        windows[token] = _LogWindow(
            scope_text=scope_text,
            as_of=as_of_text,
            rows=tuple(rows),
            sources=tuple(sources),
            size_bytes=size,
        )
    return {"log_window_ref": token, "as_of": as_of_text}


def resolve_log_snapshot(
    scope: Mapping[str, Any], token: str
) -> Tuple[Tuple[Any, ...], Tuple[Any, ...], Dict[str, str]]:
    if type(token) is not str or not token:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    scope_text = content_text(scope)
    with _LOCK:
        windows: Any = current_app.extensions.get(_EXTENSION)
        window = windows.get(token) if windows is not None else None
        if window is None or window.scope_text != scope_text:
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        windows.move_to_end(token)
    return window.rows, window.sources, {"log_window_ref": token, "as_of": window.as_of}
