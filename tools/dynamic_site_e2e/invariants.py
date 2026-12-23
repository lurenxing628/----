"""Invariants of a formal plan's public rows: resource occupancy, batch precedence and protected field facts."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from web.bootstrap.sample_constraint_checks import CapacitySpan, check_positive_interval_capacity, require

from .facts import FieldChanges


class Span(NamedTuple):
    machine_ref: Optional[str]
    operator_ref: Optional[str]
    start: datetime
    end: datetime
    role: str


def _ref(resource: Optional[Mapping[str, Any]]) -> Optional[str]:
    return None if resource is None else resource["ref"]


def row_spans(row: Mapping[str, Any]) -> Iterator[Span]:
    """Every span an internal plan row occupies: its explicit ``occupied_segments`` (actual history and planned tail)
    or, for an ordinary reservation that lists none, its own interval on its own machine and operator."""
    if row["source"] != "internal":
        return
    if row["occupied_segments"]:
        for seg in row["occupied_segments"]:
            yield Span(
                _ref(seg["machine"]),
                _ref(seg["operator"]),
                datetime.fromisoformat(seg["start"]),
                datetime.fromisoformat(seg["end"]),
                seg["role"],
            )
    else:
        yield Span(
            row["machine_ref"],
            row["operator_ref"],
            datetime.fromisoformat(row["start"]),
            datetime.fromisoformat(row["end"]),
            "planned",
        )


def _label(row: Mapping[str, Any]) -> str:
    return "{}#{}({})".format(row["batch_id"], row["sequence"], row["task_ref"][:8])


def _occupancy(
    tasks: Sequence[Mapping[str, Any]],
    operator_capacities: Mapping[str, int],
) -> Tuple[int, int]:
    held: Dict[Tuple[str, str], List[CapacitySpan]] = defaultdict(list)
    segments = 0
    for row in tasks:
        for span in row_spans(row):
            if span.start == span.end:
                continue
            segments += 1
            is_planned = span.role == "planned"
            for kind, ref in (("设备", span.machine_ref), ("人员", span.operator_ref)):
                if ref is not None:
                    held[kind, ref].append((span.start, span.end, row["operation_ref"], is_planned))
    peak_operator = 0
    for (kind, ref), spans in held.items():
        peak = check_positive_interval_capacity(
            spans,
            1 if kind == "设备" else operator_capacities[ref],
            resource_label=f"{kind}{ref[:8]}",
        )
        if kind == "人员":
            peak_operator = max(peak_operator, peak)
    return segments, peak_operator


def batch_precedence(rows: Sequence[Mapping[str, Any]]) -> int:
    """Each later operation of one batch (and piece) starts no earlier than its predecessor ends; consecutive external
    operations of one merged group share one cycle. Returns the number of ordered pairs checked."""
    chains: Dict[Tuple[str, Optional[str]], List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        chains[row["batch_id"], row["piece_id"]].append(row)
    pairs = 0
    for chain in chains.values():
        chain.sort(key=lambda row: row["sequence"])
        for first, second in zip(chain, chain[1:]):
            merged = first["source"] == second["source"] == "external" and (first["start"], first["end"]) == (
                second["start"],
                second["end"],
            )
            require(
                merged or datetime.fromisoformat(second["start"]) >= datetime.fromisoformat(first["end"]),
                "同批前后道倒挂：{} 结束 {}，{} 开始 {}".format(
                    _label(first), first["end"], _label(second), second["start"]
                ),
            )
            pairs += 1
    return pairs


def plan_invariants(
    tasks: Sequence[Mapping[str, Any]],
    *,
    operator_capacities: Mapping[str, int],
) -> Dict[str, int]:
    """Zero capacity violation per machine (cap 1) and per operator (cap K), and zero precedence inversion within a batch."""
    segments, peak_operator = _occupancy(tasks, operator_capacities=operator_capacities)
    return {
        "segments": segments,
        "peak_operator_concurrency": peak_operator,
        "precedence_pairs": batch_precedence(tasks),
    }


def protected_facts(tasks: Sequence[Mapping[str, Any]], changes: FieldChanges) -> int:
    """Every reported operation keeps exactly its reported actual segment; a completed one adds nothing planned, the WIP
    continuation occupies its planned tail up to the finish estimate and the paused remainder is the row's own positive
    interval on its machine and operator, starting no earlier than the pause release."""
    by_operation = {row["operation_ref"]: row for row in tasks}
    for fact in changes.facts:
        row = by_operation[fact.operation_ref]
        spans = list(row_spans(row))
        actual = [span for span in spans if span.role == "actual"]
        planned = [span for span in spans if span.role == "planned"]
        reported = Span(fact.machine_ref, fact.operator_ref, fact.actual_start, fact.actual_end, "actual")
        require(actual == [reported], f"{fact.label} 的实绩段没有原样保护：{actual} / {reported}")
        if fact.kind in ("complete", "other_machine"):
            require(planned == [], f"{fact.label} 已完工却仍有计划段：{planned}")
        elif fact.kind == "continuation":
            require(
                row["retention_reason"] == "wip_continuation"
                and planned
                == [Span(fact.machine_ref, fact.operator_ref, fact.actual_end, changes.finish_estimate, "planned")],
                "{} 的在制续占没有占到预计完工：{} {}".format(fact.label, row["retention_reason"], planned),
            )
        else:
            remainder = Span(
                row["machine_ref"],
                row["operator_ref"],
                datetime.fromisoformat(row["start"]),
                datetime.fromisoformat(row["end"]),
                "planned",
            )
            release_at = changes.pause_release_at
            require(
                planned == [remainder] and remainder.start >= release_at and remainder.end > remainder.start,
                f"{fact.label} 的暂停余段不是本行自身区间、或早于暂停释放时刻 {release_at}：{planned} / {remainder}",
            )
    return len(changes.facts)
