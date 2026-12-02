"""Fixed resource window anchored at each saved source's own scheduling start."""

from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from core.shared.local_datetime import LocalWindow

from .packets import HistoryPacket, LightRunPacket, RunPacket


def fixed_history_window(start: datetime, days: int) -> LocalWindow:
    """The anchor is a saved source's admitted run start."""
    return LocalWindow(start, start + timedelta(days=days), end_inclusive=False)


def source_start(packet: HistoryPacket) -> datetime:
    """The run start a source admitted; a trial's is its source's."""
    if isinstance(packet, RunPacket):
        return packet.capture["input"].dates.start
    if isinstance(packet, LightRunPacket):
        return packet.run_input.dates.start
    return packet.origin.source.dates.start


def history_window_bounds(packet: HistoryPacket) -> LocalWindow:
    return fixed_history_window(source_start(packet), 7)


def resolve_history_window(
    bounds: LocalWindow,
    *,
    common_window: Optional[LocalWindow],
    resource_window_days: int,
) -> Dict[str, Any]:
    absolute = common_window is not None
    return {
        "mode": "absolute" if absolute else "fixed_days",
        "start": bounds.start.isoformat(),
        "end": bounds.end.isoformat(),
        "days": None if absolute else resource_window_days,
        "anchor": "common_absolute_window" if absolute else "source_start",
        "time_basis": "factory_local",
        "boundary": "half_open",
        "state": "available",
        "reason": None,
        "cohort": {"machine_refs": None, "operator_refs": None},
    }
