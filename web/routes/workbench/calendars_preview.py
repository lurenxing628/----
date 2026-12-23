"""Process-local original preview objects, never reconstructed from browser facts.

The single-machine host uses one process with threaded requests. A restart loses
pending previews, not persisted command receipts. Live previews are never evicted
to make room for new ones; capacity failure asks the caller to finish/wait first.
"""

from threading import RLock
from typing import Dict, Optional

from flask import current_app

from core.models.workbench_calendar import MAX_CALENDAR_RANGE_DAYS, CalendarRangePreview
from core.models.workbench_command import WorkbenchCommandRejected

from .read_context import current_snapshot_time

_EXTENSION = "workbench_calendar_previews_v1"
_LOCK = RLock()
_MAX_PREVIEWS = 32
_MAX_RETAINED_DAYS = MAX_CALENDAR_RANGE_DAYS * 2


def _store() -> Dict[str, CalendarRangePreview]:
    return current_app.extensions.setdefault(_EXTENSION, {})


def retain_preview(preview: CalendarRangePreview, *, replace_ref: Optional[str] = None) -> None:
    """Atomically release ``replace_ref`` (if any), evict expired previews as of ``preview.created_at``, check capacity
    and register ``preview`` under a single lock acquisition."""
    with _LOCK:
        store = _store()
        for ref in list(store):
            if store[ref].expires_at <= preview.created_at:
                del store[ref]
        kept = [value for ref, value in store.items() if ref != replace_ref]
        if (
            len(kept) >= _MAX_PREVIEWS
            or sum(len(value.dates) for value in kept) + len(preview.dates) > _MAX_RETAINED_DAYS
        ):
            raise WorkbenchCommandRejected(
                "preview_capacity",
                "待确认的日历变更太多，这次没有算出变更内容。请先完成或关掉已有的变更，再点「预览变更」。",
                503,
            )
        if preview.preview_ref in store and preview.preview_ref != replace_ref:
            raise RuntimeError("同一个预览变更编号重复登记，不能替换已有内容。")
        if replace_ref is not None:
            store.pop(replace_ref, None)
        store[preview.preview_ref] = preview


def resolve_preview(ref: str) -> CalendarRangePreview:
    """Resolve a live original preview after receipt replay; the domain rechecks facts."""
    with _LOCK:
        store = _store()
        preview = store.get(ref)
        if preview is None:
            raise WorkbenchCommandRejected("stale_write", "预览变更已过期，日历没有修改。请重新点「预览变更」。")
        if preview.expires_at <= current_snapshot_time().isoformat(timespec="seconds"):
            del store[ref]
            raise WorkbenchCommandRejected("stale_write", "预览变更已过期，日历没有修改。请重新点「预览变更」。")
        return preview


def confirm_preview_live(preview: CalendarRangePreview) -> None:
    """Re-check under the write lock that the Step-0 admitted preview is still retained and live."""
    ref = preview.preview_ref
    with _LOCK:
        store = _store()
        if store.get(ref) is not preview:
            raise WorkbenchCommandRejected("stale_write", "预览变更已过期，日历没有修改。请重新点「预览变更」。")
        if preview.expires_at <= current_snapshot_time().isoformat(timespec="seconds"):
            del store[ref]
            raise WorkbenchCommandRejected("stale_write", "预览变更已过期，日历没有修改。请重新点「预览变更」。")


def release_preview(ref: str) -> None:
    with _LOCK:
        _store().pop(ref, None)
