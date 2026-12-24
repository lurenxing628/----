"""试调草稿核对里的前后关系（``EVAL_MODE_VALIDATE_ONLY`` 的 ``PredEdges`` / ``SplitGroups``）：有槽行与已开工无槽工序的
直接前序边、合并外协组相邻成员的周期，交内核裁定，宿主按原文案出问题。"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, NamedTuple, Optional, cast

from core.infrastructure.wire_codec import (
    PRED_INACTIVE,
    PRED_MISSING,
    PRED_PRESENT,
    VIOLATION_EXTERNAL_GROUP_SPLIT,
    VIOLATION_PRECEDENCE,
    VIOLATION_PREDECESSOR_INACTIVE,
    EvalCountRow,
    EvalPredEdgeRow,
    EvalResponse,
    EvalSpanRow,
)
from core.models.workbench_trial import issue
from core.services.workbench.run.schedule_row_constraints import TrialIntervals, successor_operation_label
from core.shared.local_datetime import datetime_to_us

if TYPE_CHECKING:
    from .topology import AncestorBound, DraftPredecessorTopology, UnarrangedStartedNode


class _PredEdge(NamedTuple):
    """一条直接前序边：目标是一条有槽行（``row``）或已开工的无槽工序（``node``），``start`` 是目标的开工。"""

    row: Optional[Mapping[str, Any]]
    node: Optional[UnarrangedStartedNode]
    pred_ref: str
    start: datetime
    bound: Optional[AncestorBound]


class DraftPrecedence:
    """Precedence over the rows and the started unarranged operations: direct edges check missing or inactive
    predecessors and inversions against the target-group-aware bounds ``topology`` resolved, merged external groups
    with at least two active slotted members compare adjacent ones in source order on their current spans."""

    def __init__(self, rows, intervals: TrialIntervals, unarranged_started, topology) -> None:
        self.topology: DraftPredecessorTopology = topology
        group_keys, bounds = topology.group_keys, topology.bounds
        self.edges: List[_PredEdge] = []
        for row in rows:
            op_ref = row["operation_ref"]
            group, start = group_keys[op_ref], intervals.rows[op_ref].start
            self.edges.extend(
                _PredEdge(row, None, pred_ref, start, bounds.get((pred_ref, group)))
                for pred_ref in row["original"]["predecessor_operation_refs"]
            )
        self.row_edge_count = len(self.edges)
        for node in unarranged_started:
            group = group_keys[node.operation_ref]
            self.edges.extend(
                _PredEdge(None, node, pred_ref, node.first_actual_start, bounds.get((pred_ref, group)))
                for pred_ref in node.predecessor_operation_refs
            )
        grouped: Dict[Any, List[Mapping[str, Any]]] = {}
        for row in rows:
            key = group_keys[row["operation_ref"]]
            if key is not None:
                grouped.setdefault(key, []).append(row)
        self.split_counts: List[int] = []
        self.split_rows: List[Mapping[str, Any]] = []
        for members in grouped.values():
            if len(members) > 1:
                members.sort(key=lambda r: (r["original"]["operation"]["seq"], r["original"]["operation"]["id"]))
                self.split_counts.append(len(members))
                self.split_rows.extend(members)
        self.split_spans = [intervals.rows[row["operation_ref"]].current.span for row in self.split_rows]

    def fields(self) -> Dict[str, Any]:
        return {
            "pred_row_edge_count": self.row_edge_count,
            "pred_edges": [
                EvalPredEdgeRow(
                    datetime_to_us(edge.start),
                    self._presence(edge.pred_ref),
                    edge.bound is not None,
                    0 if edge.bound is None else datetime_to_us(edge.bound.finish),
                )
                for edge in self.edges
            ],
            "split_groups": [EvalCountRow(count) for count in self.split_counts],
            "split_members": [
                EvalSpanRow(datetime_to_us(start), datetime_to_us(end)) for start, end in self.split_spans
            ],
        }

    def _presence(self, pred_ref: str) -> int:
        topology = self.topology
        if pred_ref in topology.task_refs or pred_ref in topology.outside_completed_ends:
            return PRED_PRESENT
        return PRED_INACTIVE if pred_ref in topology.inactive_predecessors else PRED_MISSING

    def issues(self, response: EvalResponse) -> List[Dict[str, Any]]:
        found = []
        for item in response.pred_issues:
            if item.code == VIOLATION_EXTERNAL_GROUP_SPLIT:
                previous, current = self.split_rows[item.idx - 1], self.split_rows[item.idx]
                found.append(
                    issue(
                        "external_group_split",
                        "合并外协组的工序必须保持同一周期。",
                        current["task_ref"],
                        previous["task_ref"],
                    )
                )
            else:
                found.append(self._edge_issue(item.code, self.edges[item.idx]))
        return found

    def _edge_issue(self, code: int, edge: _PredEdge) -> Dict[str, Any]:
        if code == VIOLATION_PRECEDENCE:
            related = cast("AncestorBound", edge.bound).task_ref
            if edge.row is not None:
                return issue("precedence_violation", "后序开工早于前序完工。", edge.row["task_ref"], related)
            return _node_issue(
                edge.node, "precedence_violation", "{label}已实际开工，前序完工不能晚于它的实际开工时间。", related
            )
        inactive = code == VIOLATION_PREDECESSOR_INACTIVE
        name = "predecessor_inactive" if inactive else "predecessor_missing"
        related = self.topology.inactive_predecessors[edge.pred_ref] if inactive else None
        if edge.row is not None:
            message = (
                "前一道工序已撤出、删除或被工艺同步替换，现场也没有它已确认完工的记录，无法核定这道工序的开工依据。"
                "请按最新现场刷新或基于新排产结果重新试调。"
                if inactive
                else "前一道工序不在这份草稿里，现场也没有它已确认完工的记录，系统定不了这道工序的开工时间。"
                "请基于已安排前道的正式计划或候选方案新增试调，或待最新现场补齐后按最新现场刷新。"
            )
            return issue(name, message, edge.row["task_ref"], related)
        template = (
            "{label}已实际开工，但前一道工序已撤出、删除或被工艺同步替换且现场没有确认完工记录，无法核定开工依据。"
            "请按最新现场刷新或基于新排产结果重新试调。"
            if inactive
            else "{label}已实际开工，但前一道工序不在这份草稿里且现场没有确认完工记录，无法核定开工依据。"
            "请基于已安排前道的正式计划或候选方案新增试调，或待最新现场补齐后按最新现场刷新。"
        )
        return _node_issue(edge.node, name, template, related)


def _node_issue(node: Any, code: str, template: str, related: Optional[str]) -> Dict[str, Any]:
    """A started unarranged operation's precedence issue: ``template`` names it by ``{label}``."""
    label = successor_operation_label(node.batch_id, node.piece_id, node.seq, node.op_type_name)
    found = issue(code, template.format(label=label), related_task_ref=related, operation_ref=node.operation_ref)
    return {**found, "batch_id": node.batch_id}
