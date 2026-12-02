from __future__ import annotations

from datetime import datetime
from heapq import heappop, heappush
from typing import Any, Dict, List, Optional, Set, Tuple

from core.algorithm_contracts.ordering import clean_resource_id

_ResourceCandidate = Tuple[datetime, int, str, str, Optional[int], Optional[int]]


def _build_nodes(
    tasks: List[Dict[str, Any]], task_intervals: Dict[str, Tuple[datetime, datetime]]
) -> Dict[str, Dict[str, Any]]:
    nodes: Dict[str, Dict[str, Any]] = {}
    for task in tasks:
        ref = task["task_ref"]
        start, end = task_intervals[ref]
        raw_segments = task["resource_segments"]
        multi = len(raw_segments) > 1
        segments = tuple(
            (
                seg_start,
                seg_end,
                clean_resource_id(machine_id),
                clean_resource_id(operator_id),
                idx if multi else None,
            )
            for idx, (seg_start, seg_end, machine_id, operator_id) in enumerate(raw_segments)
        )
        nodes[ref] = {
            "id": ref,
            "sort_id": task["operation_ref"],
            "start": start,
            "end": end,
            "segments": segments,
        }
    return nodes


def _build_prev_by_resource(
    nodes: Dict[str, Dict[str, Any]], *, resource_index: int, edge_type: str
) -> Dict[str, List[_ResourceCandidate]]:
    groups: Dict[str, List[Tuple[datetime, datetime, int, str, Optional[int]]]] = {}
    for n in nodes.values():
        order = n["order"]
        node_id = n["id"]
        for seg in n["segments"]:
            rid = seg[resource_index]
            if not rid:
                continue
            groups.setdefault(rid, []).append((seg[0], seg[1], order, node_id, seg[4]))

    prev_map: Dict[str, List[_ResourceCandidate]] = {}
    for items in groups.values():
        items.sort(key=lambda x: (x[0], x[1], x[2], x[3], -1 if x[4] is None else x[4]))
        active: List[Tuple[datetime, int, str, int, Optional[int]]] = []
        # 正时长段按 (start, ...) 升序入堆，最小堆按 (end, order, node_id, seg_sort) 严格单调弹出；
        # 仅保留最近 2 个不同 node_id 的已释放段，即可 O(1) 为任意当前段选出异节点最晚释放段。
        latest: Optional[Tuple[datetime, int, str, Optional[int]]] = None
        second_latest: Optional[Tuple[datetime, int, str, Optional[int]]] = None
        for cur_start, cur_end, cur_order, cur_node_id, cur_seg_idx in items:
            while active and active[0][0] <= cur_start:
                fin_end, fin_order, fin_node_id, _, fin_seg_idx = heappop(active)
                if latest is not None and latest[2] != fin_node_id:
                    second_latest = latest
                latest = (fin_end, fin_order, fin_node_id, fin_seg_idx)

            chosen = latest if (latest is not None and latest[2] != cur_node_id) else second_latest
            if chosen is not None:
                fin_end, fin_order, fin_node_id, fin_seg_idx = chosen
                prev_map.setdefault(cur_node_id, []).append(
                    (fin_end, fin_order, fin_node_id, edge_type, fin_seg_idx, cur_seg_idx)
                )

            heappush(
                active,
                (cur_end, cur_order, cur_node_id, -1 if cur_seg_idx is None else cur_seg_idx, cur_seg_idx),
            )

    return prev_map


def _eligible_process_edge(pn: Dict[str, Any], n: Dict[str, Any]) -> bool:
    # 工艺前驱：允许“merged 外协组”导致的同起止时间（pn.start==n.start 且 pn.end==n.end）
    return (pn["end"] <= n["start"]) or (pn["start"] == n["start"] and pn["end"] == n["end"])


def _choose_control_prev(
    nodes: Dict[str, Dict[str, Any]],
    *,
    proc_prev: Dict[str, List[str]],
    mach_prev: Dict[str, List[_ResourceCandidate]],
    op_prev: Dict[str, List[_ResourceCandidate]],
) -> Dict[str, List[_ResourceCandidate]]:
    ctrl_prev: Dict[str, List[_ResourceCandidate]] = {}
    for tid, n in nodes.items():
        cands: List[_ResourceCandidate] = []
        for pid in proc_prev[tid]:
            pn = nodes[pid]
            if _eligible_process_edge(pn, n):
                cands.append((pn["end"], pn["order"], pid, "process", None, None))
        for prev_map in (mach_prev, op_prev):
            res_cands = prev_map.get(tid)
            if res_cands:
                cands.extend(res_cands)
        if cands:
            cands.sort(key=lambda candidate: candidate[:3])
            ctrl_prev[tid] = cands
    return ctrl_prev


def _sink_id(nodes: Dict[str, Dict[str, Any]]) -> str:
    sink = max(nodes.values(), key=lambda x: (x["end"], x["order"], x["id"]))
    return sink["id"]


def _select_candidate(
    cands: Optional[List[_ResourceCandidate]],
    *,
    upto_seg: Optional[int],
    visited: Set[Tuple[str, Optional[int]]],
) -> Optional[_ResourceCandidate]:
    if not cands:
        return None
    for cand in reversed(cands):
        if (cand[2], cand[4]) in visited:
            continue
        to_seg = cand[5]
        if upto_seg is not None and to_seg is not None and to_seg > upto_seg:
            continue
        return cand
    return None


def _backtrace_chain(
    sink_id: str, *, ctrl_prev: Dict[str, List[_ResourceCandidate]]
) -> Tuple[List[str], List[Dict[str, Any]]]:
    chain_rev: List[str] = []
    edges_rev: List[Dict[str, Any]] = []
    visited: Set[Tuple[str, Optional[int]]] = set()

    cur = sink_id
    upto_seg: Optional[int] = None
    while True:
        chain_rev.append(cur)
        visited.add((cur, upto_seg))
        control = _select_candidate(ctrl_prev.get(cur), upto_seg=upto_seg, visited=visited)
        if control is None:
            break
        _, _, pred, edge_type, from_seg, to_seg = control
        edge: Dict[str, Any] = {"from": pred, "to": cur, "edge_type": edge_type}
        if from_seg is not None:
            edge["from_segment"] = from_seg
        if to_seg is not None:
            edge["to_segment"] = to_seg
        edges_rev.append(edge)
        cur = pred
        upto_seg = from_seg

    return list(dict.fromkeys(reversed(chain_rev))), list(reversed(edges_rev))


def _chain_result(nodes, proc_prev):
    mach_prev = _build_prev_by_resource(nodes, resource_index=2, edge_type="machine")
    op_prev = _build_prev_by_resource(nodes, resource_index=3, edge_type="operator")

    ctrl_prev = _choose_control_prev(nodes, proc_prev=proc_prev, mach_prev=mach_prev, op_prev=op_prev)
    chain, edges = _backtrace_chain(_sink_id(nodes), ctrl_prev=ctrl_prev)
    return {"ids": chain, "edges": edges}


def compute_critical_chain_from_dependencies(tasks, previous, *, task_intervals):
    """Use captured process edges, including joins and point operations.

    ``previous`` maps every task_ref to its acyclic in-graph process
    predecessors and ``task_intervals`` to its admitted datetime interval.
    Process order breaks equal-time ties and keeps downstream point stages in
    the chain; permanent operation identities keep adoption from changing it.
    """
    nodes = _build_nodes(tasks, task_intervals)
    if not nodes:
        return {"ids": [], "edges": []}
    counts: Dict[str, int] = {}
    following: Dict[str, List[str]] = {key: [] for key in nodes}
    ready = []
    for key, node in nodes.items():
        parents = previous[key]
        count = len(parents)
        counts[key] = count
        if count == 0:
            heappush(ready, (node["start"], node["end"], node["sort_id"], key))
        else:
            for parent in parents:
                following[parent].append(key)
    order = 0
    while ready:
        _, _, _, key = heappop(ready)
        nodes[key]["order"] = order
        order += 1
        for child in following[key]:
            counts[child] -= 1
            if counts[child] == 0:
                heappush(ready, (nodes[child]["start"], nodes[child]["end"], nodes[child]["sort_id"], child))
    return _chain_result(nodes, previous)
