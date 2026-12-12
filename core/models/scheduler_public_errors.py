from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

PUBLIC_ERROR_SCHEMA_VERSION = "1.0"
GENERIC_PUBLIC_ERROR_MESSAGE = "排产执行遇到问题，请联系管理员查看日志。"

_PUBLIC_FIELD_MAX_CHARS = 80


def _clean_text(value: Any) -> str:
    text = str(value or "").strip()
    text = text.replace("\r", " ").replace("\n", " ")
    while "  " in text:
        text = text.replace("  ", " ")
    return text


def public_safe_identifier(value: Any) -> str:
    return _clean_text(value)[:_PUBLIC_FIELD_MAX_CHARS]


def public_safe_label(value: Any) -> str:
    return _clean_text(value)[:_PUBLIC_FIELD_MAX_CHARS]


def make_public_error(
    *,
    code: str,
    message: str,
    batch_id: Any = None,
    op_id: Optional[int] = None,
    op_code: Any = None,
    seq: Optional[int] = None,
    failed_op_code: Any = None,
) -> Dict[str, Any]:
    clean_message = _clean_text(message)[:500] or GENERIC_PUBLIC_ERROR_MESSAGE
    item: Dict[str, Any] = {
        "schema_version": PUBLIC_ERROR_SCHEMA_VERSION,
        "code": code,
        "severity": "error",
        "message": clean_message,
    }

    safe_batch_id = public_safe_identifier(batch_id)
    if safe_batch_id:
        item["batch_id"] = safe_batch_id
    safe_op_code = public_safe_identifier(op_code)
    if safe_op_code:
        item["op_code"] = safe_op_code
    safe_failed_op_code = public_safe_identifier(failed_op_code)
    if safe_failed_op_code:
        item["failed_op_code"] = safe_failed_op_code

    if op_id is not None:
        item["op_id"] = op_id
    if seq is not None:
        item["seq"] = seq
    return item


def _structured_failure_message(detail: Mapping[str, Any]) -> str:
    code = detail["code"]
    op_code = public_safe_identifier(detail.get("op_code")) or "-"
    failed_op_code = public_safe_identifier(detail.get("failed_op_code")) or "-"
    if code == "missing_internal_resource":
        return f"自制工序未补全设备或人员，无法排产：工序 {op_code}"
    if code == "auto_assign_resource_pool_incomplete":
        return f"自动派工资料不完整，本次无法自动补齐设备和人员：工序 {op_code}"
    if code == "auto_assign_window_blocked":
        return (
            f"排产截止日期内无法完成：工序 {op_code}。"
            "请检查排产截止日期设置或减少排产量后再排产。"
        )
    if code == "auto_assign_no_resource_combination":
        return (
            f"自动派工没有找到可用的设备和人员组合：工序 {op_code}。"
            "请检查设备工种、人员可操作设备和资源可用时间后再排产。"
        )
    if code in ("schedule_window_exceeded", "fixed_successor_deadline_exceeded"):
        deadline = public_safe_identifier(detail.get("deadline")) or "-"
        batch_id = public_safe_identifier(detail.get("batch_id")) or "-"
        raw_end = public_safe_identifier(detail.get("estimated_end_time"))
        if detail.get("source") == "external":
            if detail.get("ext_merge_mode") == "merged":
                group_id = public_safe_identifier(detail.get("ext_group_id")) or "-"
                target = f"外协组 {group_id}"
            else:
                target = f"外协工序 {op_code}"
        else:
            target = f"自制工序 {op_code}"
        if code == "fixed_successor_deadline_exceeded":
            if raw_end:
                return f"受固定后道工序开工时间 {deadline} 限制：{target}（批次 {batch_id}）预计完工 {raw_end} 晚于后道开工"
            return f"受固定后道工序开工时间 {deadline} 限制：{target}（批次 {batch_id}）无法在后道开工前完成"
        end_time = raw_end or "-"
        return f"排产窗口截止到 {deadline}：{target}（批次 {batch_id}）预计完工 {end_time} 超出窗口"
    if code == "skipped_after_batch_failure":
        if failed_op_code != "-":
            return f"工序 {op_code}：同批前序工序 {failed_op_code} 排产失败，本次跳过。"
        return f"工序 {op_code}：同批前序工序排产失败，本次跳过。"
    if code == "graph_blocked_after_failure":
        return f"工序 {op_code}：依赖的前序工序 {failed_op_code} 排产失败，本次跳过。"
    if code == "graph_fixed_successor_order_conflict":
        return (
            f"工序 {op_code}：它的后道工序已报工，但该前道工序排产失败，"
            "报工顺序和工艺顺序不一致，本次没有继续安排该批次，请核对报工数据。"
        )
    if code == CALENDAR_NO_WORKING_TIME:
        return (
            f"工序 {op_code}：{CALENDAR_NO_WORKING_TIME_CAUSE}，本次跳过。"
            f"请核对{CALENDAR_NO_WORKING_TIME_CHECK_ITEMS}。"
        )
    if code == "predecessor_excluded":
        if failed_op_code != "-":
            return f"工序 {op_code}：前道工序 {failed_op_code} 未排入，本次跳过。"
        return f"工序 {op_code}：前道工序未排入，本次跳过。"
    raise ValueError(f"Unknown structured failure code: {code!r}")


def public_error_from_structured_failure(detail: Dict[str, Any]) -> Dict[str, Any]:
    code = detail["code"]
    message = _structured_failure_message(detail)
    return make_public_error(
        code=code,
        message=message,
        batch_id=detail["batch_id"],
        op_id=detail["op_id"],
        op_code=detail["op_code"],
        seq=detail["seq"],
        failed_op_code=detail.get("failed_op_code"),
    )


def build_public_error_records(structured_details: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    seen = set()
    for detail in structured_details:
        record = public_error_from_structured_failure(detail)
        dedupe_key = (record["code"], record["message"], record.get("op_id"), record.get("batch_id"))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        records.append(record)
    return records


CALENDAR_NO_WORKING_TIME = "calendar_no_working_time"
CALENDAR_NO_WORKING_TIME_CAUSE = "当前班表视界内没有可用工作班段（或关联人员班次已停用、被停机或占用挤满）"
CALENDAR_NO_WORKING_TIME_CHECK_ITEMS = "工作日历、个人日历、班次设置、设备停机及设备和人员占用"

UNSCHEDULED_REASON_LABELS: Dict[str, str] = {
    # 求解阶段失败明细原因码
    "schedule_window_exceeded": "超出排产结束日期",
    "auto_assign_window_blocked": "排产结束日期内无可用资源时段",
    "fixed_successor_deadline_exceeded": "受固定后道工序开工时间限制",
    "auto_assign_resource_pool_incomplete": "缺少支持该工种的可用设备",
    "auto_assign_no_resource_combination": "缺少具备资格且获授权的在岗设备人员组合",
    "missing_internal_resource": "自制工序缺少设备或人员",
    "skipped_after_batch_failure": "同批前序工序未排入",
    "graph_blocked_after_failure": "依赖的前序工序未排入",
    "graph_fixed_successor_order_conflict": "固定后道报工顺序冲突",
    # 受理跳过与前检/Worker 统一链路硬因码
    "ready_after_window": "批次齐套晚于排产结束日期",
    "material_after_window": "物料到齐晚于排产结束日期",
    "material_not_ready": "物料未到齐暂未安排",
    "batch_not_ready": "批次未确认齐套",
    "material_review_required": "物料齐套待复核",
    "material_unknown": "物料到料日期无效",
    "machine_missing": "设备缺失、已停用或与工种不匹配",
    "operator_missing": "人员缺失或不在岗",
    "operator_skill_missing": "人员缺少该工种资格",
    "machine_authorization_missing": "人员缺少该设备操作授权",
    "predecessor_excluded": "前道工序未排入",
    "auto_assign_missing_machine_pool": "缺少支持该工种的已启用设备",
    "auto_assign_no_operator_combination": "缺少具备资格且获授权的在岗设备人员组合",
    "execution_resource_interval_unknown": "涉及范围外未确认占用时段的设备或人员",
    CALENDAR_NO_WORKING_TIME: "当前班表视界内无可用工作班段",
}

_WINDOW_SKIP_CODES: FrozenSet[str] = frozenset({"ready_after_window", "material_after_window"})
_RESOURCE_GAP_CODES: FrozenSet[str] = frozenset({
    "machine_missing",
    "operator_missing",
    "operator_skill_missing",
    "machine_authorization_missing",
})
_SOLVER_WINDOW_CODES: FrozenSet[str] = frozenset({"schedule_window_exceeded", "auto_assign_window_blocked"})
_SOLVER_CASCADE_CODES: FrozenSet[str] = frozenset({"skipped_after_batch_failure", "graph_blocked_after_failure"})


@dataclass(frozen=True)
class SupernodeTopology:
    """按 ``predecessor_refs`` 将指定可合并外协组收缩为单一超节点后的稳定拓扑视图。"""

    topo_nodes: Tuple[Tuple[str, Any], ...]
    node_members: Dict[Tuple[str, Any], Tuple[Mapping[str, Any], ...]]
    outside_preds_by_node: Dict[Tuple[str, Any], Tuple[str, ...]]


def build_supernode_topology(
    rows: Sequence[Mapping[str, Any]],
    *,
    movable_group_by_op_id: Mapping[int, Any],
) -> SupernodeTopology:
    """按真实 ``predecessor_refs`` 将 ``movable_group_by_op_id`` 中的合并外协组收缩为单一超节点并做稳定拓扑排序。"""
    node_of_ref: Dict[str, Tuple[str, Any]] = {}
    members_mut: Dict[Tuple[str, Any], List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        op_ref = row["operation_ref"]
        group = movable_group_by_op_id.get(row["op_id"])
        node_key: Tuple[str, Any] = ("group", group) if group is not None else ("op", op_ref)
        node_of_ref[op_ref] = node_key
        members_mut[node_key].append(row)

    node_members = {key: tuple(members) for key, members in members_mut.items()}
    node_order_key = {key: min(m["operation_ref"] for m in members) for key, members in node_members.items()}
    indegree: Dict[Tuple[str, Any], int] = {}
    dependents: Dict[Tuple[str, Any], List[Tuple[str, Any]]] = defaultdict(list)
    outside_preds_by_node: Dict[Tuple[str, Any], Tuple[str, ...]] = {}
    for key, members in node_members.items():
        outside_preds: List[str] = []
        seen_preds: Set[str] = set()
        pred_nodes: Set[Tuple[str, Any]] = set()
        for m in members:
            for pred in m["predecessor_refs"]:
                pred_node = node_of_ref.get(pred)
                if pred_node is None or pred_node == key:
                    continue
                pred_nodes.add(pred_node)
                if pred not in seen_preds:
                    seen_preds.add(pred)
                    outside_preds.append(pred)
        outside_preds_by_node[key] = tuple(outside_preds)
        indegree[key] = len(pred_nodes)
        for pred_node in pred_nodes:
            dependents[pred_node].append(key)

    heap = [(node_order_key[key], key) for key, deg in indegree.items() if deg == 0]
    heapq.heapify(heap)
    topo_nodes: List[Tuple[str, Any]] = []
    while heap:
        _, key = heapq.heappop(heap)
        topo_nodes.append(key)
        for nxt in dependents.get(key, ()):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, (node_order_key[nxt], nxt))
    return SupernodeTopology(
        topo_nodes=tuple(topo_nodes),
        node_members=node_members,
        outside_preds_by_node=outside_preds_by_node,
    )


def _failure_code_rank(code: str) -> int:
    if code in _SOLVER_CASCADE_CODES:
        return 2
    if code in _SOLVER_WINDOW_CODES:
        return 1
    return 0


def _select_primary_failures_by_op(
    failure_details: Sequence[Mapping[str, Any]],
) -> Dict[int, Mapping[str, Any]]:
    best_by_op: Dict[int, Mapping[str, Any]] = {}
    for detail in failure_details:
        op_id = detail["op_id"]
        prev = best_by_op.get(op_id)
        if prev is None or _failure_code_rank(detail["code"]) < _failure_code_rank(prev["code"]):
            best_by_op[op_id] = detail
    return best_by_op


def failure_reasons_by_op_id(
    failure_details: Sequence[Mapping[str, Any]],
) -> Dict[int, Dict[str, str]]:
    """按主因优先级为每道求解或准入失败工序提取唯一结构化 ``{code, message}``。"""
    best_by_op = _select_primary_failures_by_op(failure_details)
    return {
        op_id: {
            "code": detail["code"],
            "message": _structured_failure_message(detail),
        }
        for op_id, detail in best_by_op.items()
    }


def summarize_unscheduled_reasons(
    failure_details: Sequence[Mapping[str, Any]],
    dispositions: Iterable[Mapping[str, Any]],
    *,
    missing_resource_policy: str,
    scheduled_op_ids: AbstractSet[int],
    closed_out_op_ids: AbstractSet[int],
    hard_reason_by_op: Mapping[int, str],
    group_by_op_id: Mapping[int, Any],
) -> Dict[str, Any]:
    """零行拒绝与 partial 方案共用的未排原因归类与可扩窗释放唯一判据。

    - 汇总按工序去重（每道未排工序恰好计入 1 次主因）；
    - ``has_window_truncation`` 严格等于「至少存在一条被证实可扩窗释放的未排链」：自身具备可用合格资源（或合法外协周期）、
      所有必经前序已满足或可在同一扩窗内满足、无固定后道冲突，且链上存在明确窗口截断证据；硬因仅沿受影响的必经边与
      合并外协超节点传播，独立健康可释放批次仍可提供有效扩窗证据。
    """
    counts: Counter = Counter()
    primary_failures = _select_primary_failures_by_op(failure_details)
    has_window_evidence = False

    disp_list = list(dispositions)
    allowed_non_hard = (
        _WINDOW_SKIP_CODES
        | {"predecessor_excluded"}
        | (_RESOURCE_GAP_CODES if missing_resource_policy == "auto_assign" else frozenset())
    )

    movable_groups = {
        op_id: group
        for op_id, group in group_by_op_id.items()
        if op_id not in closed_out_op_ids and op_id not in scheduled_op_ids
    }
    topo = build_supernode_topology(disp_list, movable_group_by_op_id=movable_groups)
    ref_state: Dict[str, str] = {}

    for key in topo.topo_nodes:
        members = topo.node_members[key]
        outside_preds = topo.outside_preds_by_node[key]
        preds_ok = all(ref_state[p] in ("satisfied", "expandable") for p in outside_preds)
        pred_expandable = any(ref_state[p] == "expandable" for p in outside_preds)

        if key[0] == "op":
            row = members[0]
            op_ref = row["operation_ref"]
            op_id = row["op_id"]
            if op_id in closed_out_op_ids or op_id in scheduled_op_ids:
                ref_state[op_ref] = "satisfied"
            elif op_id in primary_failures:
                f_code = primary_failures[op_id]["code"]
                counts[f_code] += 1
                if f_code in _SOLVER_WINDOW_CODES and preds_ok and op_id not in hard_reason_by_op:
                    ref_state[op_ref] = "expandable"
                    has_window_evidence = True
                elif f_code in _SOLVER_CASCADE_CODES and preds_ok and pred_expandable:
                    ref_state[op_ref] = "expandable"
                else:
                    ref_state[op_ref] = "hard_blocked"
            elif row["status"] == "skipped":
                codes = [item["code"] for item in row["issues"]]
                own_hard = hard_reason_by_op.get(op_id)
                if own_hard is None:
                    own_hard = next((c for c in codes if c not in allowed_non_hard), None)
                has_win_skip = any(c in _WINDOW_SKIP_CODES for c in codes)
                if own_hard is None and preds_ok and (has_win_skip or pred_expandable):
                    ref_state[op_ref] = "expandable"
                    if has_win_skip:
                        has_window_evidence = True
                    chosen = next((c for c in codes if c in _WINDOW_SKIP_CODES), codes[0])
                else:
                    ref_state[op_ref] = "hard_blocked"
                    if own_hard is not None:
                        chosen = own_hard
                    elif not preds_ok:
                        chosen = "predecessor_excluded"
                    else:
                        chosen = codes[0]
                counts[chosen] += 1
            else:
                ref_state[op_ref] = "hard_blocked"
        else:
            group_has_hard = False
            group_has_win_evidence = False
            member_meta: List[Tuple[Mapping[str, Any], Optional[str], Optional[str], List[str]]] = []
            first_group_hard: Optional[str] = None
            for row in members:
                op_id = row["op_id"]
                failure = primary_failures.get(op_id)
                f_code = None if failure is None else failure["code"]
                if f_code is not None:
                    own_hard = hard_reason_by_op.get(op_id)
                    if own_hard is None and f_code not in (_SOLVER_WINDOW_CODES | _SOLVER_CASCADE_CODES):
                        own_hard = f_code
                    if own_hard is not None:
                        group_has_hard = True
                        if first_group_hard is None:
                            first_group_hard = own_hard
                    elif f_code in _SOLVER_WINDOW_CODES:
                        group_has_win_evidence = True
                    member_meta.append((row, f_code, own_hard, []))
                elif row["status"] == "skipped":
                    codes = [item["code"] for item in row["issues"]]
                    own_hard = hard_reason_by_op.get(op_id)
                    if own_hard is None:
                        own_hard = next((c for c in codes if c not in allowed_non_hard), None)
                    if own_hard is not None:
                        group_has_hard = True
                        if first_group_hard is None:
                            first_group_hard = own_hard
                    elif any(c in _WINDOW_SKIP_CODES for c in codes):
                        group_has_win_evidence = True
                    member_meta.append((row, None, own_hard, codes))
                else:
                    group_has_hard = True
                    member_meta.append((row, None, None, []))

            group_expandable = (not group_has_hard) and preds_ok and (group_has_win_evidence or pred_expandable)
            if group_expandable and group_has_win_evidence:
                has_window_evidence = True
            for row, f_code, own_hard, codes in member_meta:
                ref_state[row["operation_ref"]] = "expandable" if group_expandable else "hard_blocked"
                if f_code is not None:
                    counts[f_code] += 1
                elif codes:
                    if group_expandable:
                        chosen = next((c for c in codes if c in _WINDOW_SKIP_CODES), codes[0])
                    elif own_hard is not None:
                        chosen = own_hard
                    elif not preds_ok:
                        chosen = "predecessor_excluded"
                    elif first_group_hard is not None:
                        chosen = first_group_hard
                    else:
                        chosen = codes[0]
                    counts[chosen] += 1

    items = [
        {
            "code": code,
            "label": UNSCHEDULED_REASON_LABELS.get(code, "其他原因未排入"),
            "operation_count": count,
        }
        for code, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    return {"has_window_truncation": has_window_evidence, "items": items}


__all__ = [
    "CALENDAR_NO_WORKING_TIME",
    "CALENDAR_NO_WORKING_TIME_CAUSE",
    "CALENDAR_NO_WORKING_TIME_CHECK_ITEMS",
    "GENERIC_PUBLIC_ERROR_MESSAGE",
    "PUBLIC_ERROR_SCHEMA_VERSION",
    "SupernodeTopology",
    "UNSCHEDULED_REASON_LABELS",
    "build_public_error_records",
    "build_supernode_topology",
    "failure_reasons_by_op_id",
    "make_public_error",
    "public_error_from_structured_failure",
    "public_safe_identifier",
    "public_safe_label",
    "summarize_unscheduled_reasons",
]
