"""Invariants of a formal plan's public rows: resource occupancy, batch precedence, batch quantities and field facts."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from web.sample_suite.sample_constraint_checks import CapacitySpan, check_positive_interval_capacity, require

from .facts import FieldChanges

MergedGroupKey = Tuple[str, Optional[str], str]  # (batch_id, piece_id, operation_ref)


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


def normalized_occupancy(row: Mapping[str, Any]) -> List[Tuple[Optional[str], Optional[str], str, str]]:
    """Normalize occupied resource intervals across candidate, trial draft and formal plan task DTOs.

    External rows and point events occupy no internal resource interval; ordinary internal reservations with empty
    ``occupied_segments`` fall back to their own ``(machine, operator, start, end)`` interval."""
    if "occupancy" in row:
        return [(seg["machine_ref"], seg["operator_ref"], seg["start"], seg["end"]) for seg in row["occupancy"]]
    if row["source"] != "internal":
        return []
    if row["occupied_segments"]:
        return [
            (_ref(seg["machine"]), _ref(seg["operator"]), seg["start"], seg["end"]) for seg in row["occupied_segments"]
        ]
    if row["start"] == row["end"]:
        return []
    machine_ref = row["machine_ref"] if "machine_ref" in row else _ref(row["machine"])
    operator_ref = row["operator_ref"] if "operator_ref" in row else _ref(row["operator"])
    return [(machine_ref, operator_ref, row["start"], row["end"])]


def normalized_role_occupancy(row: Mapping[str, Any]) -> List[Tuple[Optional[str], Optional[str], str, str, str]]:
    """Normalize candidate or formal plan task intervals including segment ``role``."""
    if row["source"] != "internal":
        return []
    if row["occupied_segments"]:
        return [
            (_ref(seg["machine"]), _ref(seg["operator"]), seg["start"], seg["end"], seg["role"])
            for seg in row["occupied_segments"]
        ]
    if row["start"] == row["end"]:
        return []
    machine_ref = row["machine_ref"] if "machine_ref" in row else _ref(row["machine"])
    operator_ref = row["operator_ref"] if "operator_ref" in row else _ref(row["operator"])
    return [(machine_ref, operator_ref, row["start"], row["end"], "planned")]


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


def batch_precedence(
    rows: Sequence[Mapping[str, Any]],
    *,
    merged_external_groups: Optional[Mapping[MergedGroupKey, str]] = None,
) -> int:
    """Each later operation of one batch (and piece) starts no earlier than its predecessor ends; only consecutive
    external operations belonging to the same ``(batch_id, piece_id, group_key)`` in ``merged_external_groups`` may
    share an identical cycle. When ``merged_external_groups`` is omitted, accidental same-window overlaps are rejected."""
    chains: Dict[Tuple[str, Optional[str]], List[Mapping[str, Any]]] = defaultdict(list)
    group_windows: Dict[Tuple[str, Optional[str], str], Set[Tuple[str, str]]] = defaultdict(set)
    seen_members = 0
    for row in rows:
        chains[row["batch_id"], row["piece_id"]].append(row)
        if merged_external_groups is not None:
            key = (row["batch_id"], row["piece_id"], row["operation_ref"])
            group_key = merged_external_groups.get(key)
            if group_key is not None:
                require(row["source"] == "external", f"合并外协组成员不是外协工序：{_label(row)}")
                group_windows[row["batch_id"], row["piece_id"], group_key].add((row["start"], row["end"]))
                seen_members += 1
    if merged_external_groups is not None:
        require(
            seen_members == len(merged_external_groups),
            f"计划内命中的合并外协成员数与蓝图不一致：{seen_members} / {len(merged_external_groups)}",
        )
        for group_id, windows in group_windows.items():
            require(len(windows) == 1, f"同一合并外协组成员起止不一致：{group_id} -> {windows}")

    pairs = 0
    for chain in chains.values():
        chain.sort(key=lambda row: row["sequence"])
        for first, second in zip(chain, chain[1:]):
            g1 = (
                None
                if merged_external_groups is None
                else merged_external_groups.get((first["batch_id"], first["piece_id"], first["operation_ref"]))
            )
            g2 = (
                None
                if merged_external_groups is None
                else merged_external_groups.get((second["batch_id"], second["piece_id"], second["operation_ref"]))
            )
            if g1 is None or g1 != g2:
                require(
                    datetime.fromisoformat(second["start"]) >= datetime.fromisoformat(first["end"]),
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
    merged_external_groups: Optional[Mapping[MergedGroupKey, str]] = None,
) -> Dict[str, int]:
    """Zero capacity violation per machine (cap 1) and per operator (cap K), and zero precedence inversion within a batch."""
    segments, peak_operator = _occupancy(tasks, operator_capacities=operator_capacities)
    return {
        "segments": segments,
        "peak_operator_concurrency": peak_operator,
        "precedence_pairs": batch_precedence(tasks, merged_external_groups=merged_external_groups),
    }


def check_batch_scope_and_quantities(
    tasks: Sequence[Mapping[str, Any]],
    expected_op_refs: Set[str],
    expected_batch_quantities: Mapping[str, int],
) -> int:
    """Verify exact unique operation set and per-batch quantity on every task row; return total batch pieces."""
    op_refs = {row["operation_ref"] for row in tasks}
    require(
        len(tasks) == len(op_refs) == len(expected_op_refs) and op_refs == expected_op_refs,
        f"计划工序全集或唯一数不符：行{len(tasks)} 唯一{len(op_refs)} / 应{len(expected_op_refs)}",
    )
    by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in tasks:
        by_batch[row["batch_id"]].append(row)
    require(
        set(by_batch) == set(expected_batch_quantities),
        f"计划批次集合与期望不一致：{len(by_batch)} / {len(expected_batch_quantities)}",
    )
    for batch_id, expected_qty in expected_batch_quantities.items():
        for row in by_batch[batch_id]:
            require(
                row["batch_quantity"] == expected_qty and row["quantity"] == expected_qty,
                f"批次 {batch_id}#{row['sequence']} 件数不符：{row['batch_quantity']}/{row['quantity']} != {expected_qty}",
            )
    return sum(expected_batch_quantities.values())


def check_candidate_external_groups(
    candidate_tasks: Sequence[Mapping[str, Any]],
    merged_external_groups: Mapping[MergedGroupKey, str],
) -> int:
    """Cross-check candidate ``operation_effort.external_group_id`` partition against blueprint merged groups."""
    cand_groups: Dict[Tuple[str, Optional[str], str], Set[str]] = defaultdict(set)
    for row in candidate_tasks:
        group_id = row["operation_effort"]["external_group_id"]
        if group_id is not None:
            require(row["source"] == "external", f"候选非外协工序带了外协组号：{row['operation_ref']}")
            cand_groups[row["batch_label"], row["piece_id"], group_id].add(row["operation_ref"])
    expected_groups: Dict[Tuple[str, Optional[str], str], Set[str]] = defaultdict(set)
    for (batch_id, piece_id, op_ref), group_key in merged_external_groups.items():
        expected_groups[batch_id, piece_id, group_key].add(op_ref)
    cand_partition = {(b, p, frozenset(ops)) for (b, p, _), ops in cand_groups.items()}
    expected_partition = {(b, p, frozenset(ops)) for (b, p, _), ops in expected_groups.items()}
    require(
        cand_partition == expected_partition,
        f"候选合并外协组划分与蓝图不一致：候选 {len(cand_partition)} 组 / 蓝图 {len(expected_partition)} 组",
    )
    return sum(len(ops) for ops in expected_groups.values())


def protected_facts(tasks: Sequence[Mapping[str, Any]], changes: FieldChanges) -> int:
    """Every reported operation keeps its exact ordered segment sequence: ``[reported]`` when completed,
    ``[reported, tail]`` when continuing WIP, and ``[reported, remainder]`` when paused (with ``remainder`` matching
    the row's own positive interval starting no earlier than the pause release)."""
    by_operation = {row["operation_ref"]: row for row in tasks}
    for fact in changes.facts:
        row = by_operation[fact.operation_ref]
        spans = list(row_spans(row))
        reported = Span(fact.machine_ref, fact.operator_ref, fact.actual_start, fact.actual_end, "actual")
        if fact.kind in ("complete", "other_machine"):
            require(spans == [reported], f"{fact.label} 的实占段顺序或内容不是原样实绩段：{spans} / {[reported]}")
        elif fact.kind == "continuation":
            tail = Span(fact.machine_ref, fact.operator_ref, fact.actual_end, changes.finish_estimate, "planned")
            require(
                row["retention_reason"] == "wip_continuation" and spans == [reported, tail],
                f"{fact.label} 的在制续占段序或预计完工不符：{row['retention_reason']} {spans} / {[reported, tail]}",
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
                spans == [reported, remainder] and remainder.start >= release_at and remainder.end > remainder.start,
                f"{fact.label} 的暂停余段顺序异常、不是本行自身区间或早于释放时刻 {release_at}：{spans} / {[reported, remainder]}",
            )
    return len(changes.facts)
