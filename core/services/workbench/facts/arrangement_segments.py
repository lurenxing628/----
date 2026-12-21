"""Single ordered segment expansion for historical actuals and planned reservations.

Every internal arrangement expands through ``arrangement_segments`` so narrow-window
matching, resource lanes, operator/machine filtering, Gantt resource edges and exports
share one chronological segment sequence with explicit ``actual`` vs ``planned`` roles.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from core.models.enums import RetentionReason, SourceType

from .zero_duration import overlaps


@dataclass(frozen=True)
class HistorySegment:
    """One positive-duration historical actual occupancy segment."""

    start: datetime
    end: datetime
    machine: Any
    operator: Any
    report_ref: Optional[str] = None


@dataclass(frozen=True)
class ArrangementSegment:
    """One chronologically ordered resource-occupancy segment of an arrangement."""

    role: str
    index: int
    start: datetime
    end: datetime
    machine: Any
    operator: Any
    report_ref: Optional[str] = None


def frozen_history_segments(
    raw_segments: Optional[Sequence[Mapping[str, Any]]],
) -> Tuple[HistorySegment, ...]:
    """Decode frozen official-baseline historical segment dicts into typed ``HistorySegment`` items."""
    if not raw_segments:
        return ()
    return tuple(
        HistorySegment(
            start=datetime.fromisoformat(seg["start"]),
            end=datetime.fromisoformat(seg["end"]),
            machine={"ref": seg["machine_ref"], "label": seg["machine_label"]},
            operator={"ref": seg["operator_ref"], "label": seg["operator_label"]},
            report_ref=seg["report_ref"],
        )
        for seg in raw_segments
    )


def arrangement_segments(
    *,
    source: str,
    retention_reason: Optional[str],
    interval: Tuple[datetime, datetime],
    machine: Any,
    operator: Any,
    history: Sequence[HistorySegment],
) -> Tuple[ArrangementSegment, ...]:
    """Expand an internal arrangement into chronologically ordered resource-occupancy segments.

    - External work occupies no internal machine/operator resources.
    - Execution seeds (``retention_reason == 'report_protected'``) expand only their
      historical actual segments (point seeds have none).
    - Planned internal rows carrying frozen historical segments (WIP continuation or paused
      remainder) expand all historical actual segments plus their positive-duration planned
      segment (``role='planned'``, ``report_ref=None``).
    - Ordinary positive-duration internal planned rows expand their single planned segment
      (zero-duration point events occupy none).
    """
    if source != SourceType.INTERNAL.value:
        return ()
    start, end = interval
    if retention_reason == RetentionReason.REPORT_PROTECTED.value:
        ordered = sorted(history, key=lambda seg: (seg.start, seg.end))
        return tuple(
            ArrangementSegment(
                role="actual",
                index=idx,
                start=seg.start,
                end=seg.end,
                machine=seg.machine,
                operator=seg.operator,
                report_ref=seg.report_ref,
            )
            for idx, seg in enumerate(ordered)
        )
    if not history:
        if start < end:
            return (
                ArrangementSegment(
                    role="planned",
                    index=0,
                    start=start,
                    end=end,
                    machine=machine,
                    operator=operator,
                    report_ref=None,
                ),
            )
        return ()
    entries: List[Tuple[datetime, datetime, int, str, Any, Any, Optional[str]]] = [
        (seg.start, seg.end, 0, "actual", seg.machine, seg.operator, seg.report_ref)
        for seg in history
    ]
    if start < end:
        entries.append((start, end, 1, "planned", machine, operator, None))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(
        ArrangementSegment(
            role=role,
            index=idx,
            start=seg_start,
            end=seg_end,
            machine=seg_machine,
            operator=seg_operator,
            report_ref=report_ref,
        )
        for idx, (seg_start, seg_end, _, role, seg_machine, seg_operator, report_ref) in enumerate(entries)
    )


def occupied_resource_refs(segments: Sequence[ArrangementSegment]) -> Tuple[List[str], List[str]]:
    """Distinct machine and operator permanent refs in chronological segment order."""
    machines = list(dict.fromkeys(seg.machine["ref"] for seg in segments if seg.machine is not None))
    operators = list(dict.fromkeys(seg.operator["ref"] for seg in segments if seg.operator is not None))
    return machines, operators


def arrangement_resource_refs(arrangement: Mapping[str, Any]) -> Iterator[str]:
    """Yield machine and operator permanent refs named by ``arrangement`` and every entry in ``occupied_segments``."""
    for kind in ("machine", "operator"):
        resource = arrangement[kind]
        if resource is not None:
            yield resource["ref"]
    for segment in arrangement["occupied_segments"]:
        for kind in ("machine", "operator"):
            resource = segment[kind]
            if resource is not None:
                yield resource["ref"]


def has_public_segments(segments: Sequence[ArrangementSegment]) -> bool:
    """Whether ``segments`` exposes explicit public ``occupied_segments`` entries."""
    return bool(segments) and (len(segments) != 1 or segments[0].role != "planned")


def occupied_segment_dtos(segments: Sequence[ArrangementSegment]) -> List[Dict[str, Any]]:
    """Public ``occupied_segments`` list for task DTOs.

    Ordinary single-segment planned reservations omit explicit segments (``[]``); execution
    seeds and segmented WIP/paused rows emit every ordered segment with explicit ``role``.
    """
    if not has_public_segments(segments):
        return []
    return [
        {
            "role": seg.role,
            "start": seg.start.isoformat(),
            "end": seg.end.isoformat(),
            "machine": seg.machine,
            "operator": seg.operator,
        }
        for seg in segments
    ]


def arrangement_overlaps_window(
    interval: Tuple[datetime, datetime],
    history: Sequence[HistorySegment],
    start: datetime,
    end: datetime,
) -> bool:
    """True when an arrangement's own interval (or point) or any historical segment intersects ``[start, end)``."""
    return overlaps(interval[0], interval[1], start, end) or any(
        seg.start < end and seg.end > start for seg in history
    )


def occupied_segments_overlap_window(
    interval: Tuple[datetime, datetime],
    occupied_segments: Sequence[Mapping[str, Any]],
    start: datetime,
    end: datetime,
) -> bool:
    """True when a projected arrangement's interval or any of its ``occupied_segments`` intersects ``[start, end)``."""
    return overlaps(interval[0], interval[1], start, end) or any(
        datetime.fromisoformat(seg["start"]) < end and datetime.fromisoformat(seg["end"]) > start
        for seg in occupied_segments
    )
