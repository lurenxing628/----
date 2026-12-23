"""Dynamic navigation target builder for delay diagnosis, aligned with NAVIGATION_RULES.

Navigation targets are never stored in persisted read models; every read path attaches
them on the fly using permanent refs and the active carrier context.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Set, Tuple


def _target(
    label: str,
    view: str,
    context: Dict[str, Any],
    *,
    locate_board: bool = False,
) -> Dict[str, Any]:
    return {
        "label": label,
        "view": view,
        "context": context,
        "locate_board": locate_board,
        "enabled": True,
        "reason": None,
    }


def _clean_context(raw: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in raw.items() if value is not None}


def _focus_label(base_label: str, focus: Mapping[str, Any], *, include_segment: bool = True) -> str:
    op_label = focus["label"]
    seg_index = focus.get("segment_index") if include_segment else None
    if seg_index is not None:
        return f"{base_label}（{op_label}，第{seg_index + 1}段）"
    return f"{base_label}（{op_label}）"


_GanttIdentity = Tuple[str, str, Optional[int]]


def _carrier_modes(carrier: str, nav_context: Mapping[str, Any]) -> Tuple[bool, bool]:
    use_official = carrier in ("official_plan", "dashboard", "report_overdue") or (
        carrier == "decision" and nav_context.get("side_kind") == "official"
    )
    use_candidate = carrier == "candidate" or (carrier == "decision" and nav_context.get("side_kind") != "official")
    return use_official, use_candidate


def _gantt_target_for_focus(
    focus: Mapping[str, Any],
    *,
    use_official: bool,
    use_candidate: bool,
    nav_context: Mapping[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[_GanttIdentity, Dict[str, Any]]], Optional[_GanttIdentity]]:
    """Split a focus's Gantt locate button into specific resource-axis vs generic operation locate."""
    focus_kind = focus["focus_kind"]
    op_ref = focus["operation_ref"]
    plan_ref = nav_context.get("plan_ref")
    run_ref = nav_context.get("run_ref")
    candidate_ref = nav_context.get("candidate_ref")
    seg_index = focus.get("segment_index")
    if use_official and plan_ref:
        task_ref = focus["task_ref"]
        if task_ref:
            ctx: Dict[str, Any] = {"plan_ref": plan_ref, "selected_task_ref": task_ref}
            if seg_index is not None:
                ctx["selected_segment_index"] = seg_index
            identity: _GanttIdentity = ("official", task_ref, seg_index)
            return (
                None,
                (identity, _target(_focus_label("在计划甘特定位工序", focus), "gantt", ctx, locate_board=True)),
                None,
            )
    elif use_candidate and run_ref and candidate_ref and op_ref:
        row_ref = focus["row_ref"]
        if row_ref:
            ctx = {
                "run_ref": run_ref,
                "candidate_ref": candidate_ref,
                "selected_row_ref": row_ref,
                "operation_ref": op_ref,
            }
            if seg_index is not None:
                ctx["selected_segment_index"] = seg_index
            identity = ("candidate", row_ref, seg_index)
            if focus_kind == "machine" and focus.get("machine_ref"):
                ctx["resource_kind"] = "machine"
                ctx["resource_ref"] = focus["machine_ref"]
                return (
                    _target(_focus_label("在候选甘特查看设备安排", focus), "gantt", ctx, locate_board=True),
                    None,
                    identity,
                )
            if focus_kind == "operator" and focus.get("operator_ref"):
                ctx["resource_kind"] = "operator"
                ctx["resource_ref"] = focus["operator_ref"]
                return (
                    _target(_focus_label("在候选甘特查看人员安排", focus), "gantt", ctx, locate_board=True),
                    None,
                    identity,
                )
            return (
                None,
                (identity, _target(_focus_label("在候选甘特定位工序", focus), "gantt", ctx, locate_board=True)),
                None,
            )
    return None, None, None


def _resource_and_domain_targets(
    focus: Mapping[str, Any],
    *,
    carrier: str,
    batch_ref: Optional[str],
    nav_context: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    targets: List[Dict[str, Any]] = []
    focus_kind = focus["focus_kind"]
    plan_ref = nav_context.get("plan_ref")
    task_ref = focus["task_ref"]
    op_ref = focus["operation_ref"]
    # 试调场景中仅当根来源是正式计划（nav_context 携带其 plan_ref）且 focus 持有原正式任务 ref 时，
    # 才带 plan_ref + task_ref 跳现场记录/实际甘特；否则只传 operation_ref 防止 404。
    if carrier == "trial" and not (plan_ref and task_ref):
        field_plan_ref = None
        field_task_ref = None
    else:
        field_plan_ref = plan_ref
        field_task_ref = task_ref
    if focus_kind in ("downtime", "machine") and focus.get("machine_ref"):
        targets.append(
            _target(
                _focus_label("查看设备资料", focus),
                "process",
                {"source": "production", "kind": "machine", "entity_ref": focus["machine_ref"]},
            )
        )
    elif focus_kind == "operator" and focus.get("operator_ref"):
        targets.append(
            _target(
                _focus_label("查看人员资料", focus),
                "process",
                {"source": "production", "kind": "operator", "entity_ref": focus["operator_ref"]},
            )
        )
    elif focus_kind == "gate":
        gate_kind = focus["gate_kind"]
        if gate_kind in ("ready", "material") and batch_ref:
            targets.append(
                _target(
                    "查看批次与物料",
                    "batches",
                    {"entity_ref": batch_ref, "focus": "unready"},
                )
            )
        elif gate_kind == "pause":
            ctx = _clean_context({"plan_ref": field_plan_ref, "task_ref": field_task_ref, "operation_ref": op_ref})
            targets.append(_target(_focus_label("查看现场记录", focus, include_segment=False), "field", ctx))
    if focus["is_external"]:
        targets.append(_target("查看外协收发", "outsourcing", {}))
    if focus["is_actual"]:
        ctx = _clean_context({"plan_ref": field_plan_ref, "task_ref": field_task_ref, "operation_ref": op_ref})
        report_ref = focus["report_ref"]
        ctx_fg = {**ctx, "report_ref": report_ref} if (field_task_ref and report_ref) else ctx
        if field_plan_ref:
            targets.append(
                _target(_focus_label("查看现场实际甘特", focus, include_segment=False), "fieldgantt", ctx_fg)
            )
        targets.append(_target(_focus_label("查看现场记录", focus, include_segment=False), "field", ctx))
    return targets


def _dedupe_targets(candidates: List[Dict[str, Any]], limit: int = 5) -> List[Dict[str, Any]]:
    seen: Set[Tuple[str, Tuple[Tuple[str, Any], ...]]] = set()
    result: List[Dict[str, Any]] = []
    for item in candidates:
        sig = (item["view"], tuple(sorted(item["context"].items())))
        if sig in seen:
            continue
        seen.add(sig)
        result.append(item)
        if len(result) >= limit:
            break
    label_counts: Dict[str, int] = {}
    for item in result:
        label_counts[item["label"]] = label_counts.get(item["label"], 0) + 1
    if any(count > 1 for count in label_counts.values()):
        label_ordinals: Dict[str, int] = {}
        for item in result:
            base = item["label"]
            if label_counts[base] > 1:
                ordinal = label_ordinals.get(base, 0) + 1
                label_ordinals[base] = ordinal
                item["label"] = f"{base}（{ordinal}）"
    return result


def build_check_targets(
    nav_facts: Mapping[str, Any],
    *,
    carrier: str,
    kind: str,
    nav_context: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    """Build NAVIGATION_RULES-compliant check targets for ``carrier`` from structured ``nav_facts``."""
    batch_ref = nav_facts["batch_ref"] or nav_context.get("batch_ref")
    plan_ref = nav_context.get("plan_ref")
    run_ref = nav_context.get("run_ref")
    candidate_ref = nav_context.get("candidate_ref")

    if kind == "invalid_due":
        candidates: List[Dict[str, Any]] = []
        if batch_ref:
            candidates.append(_target("到批次管理核对交期", "batches", {"entity_ref": batch_ref}))
        return _dedupe_targets(candidates)

    use_official, use_candidate = _carrier_modes(carrier, nav_context)

    priority1: List[Dict[str, Any]] = []
    priority2: List[Dict[str, Any]] = []
    priority3_raw: List[Tuple[_GanttIdentity, Dict[str, Any]]] = []
    covered_gantt_keys: Set[_GanttIdentity] = set()
    priority4: List[Dict[str, Any]] = []

    calendar_date = nav_facts.get("calendar_date")
    if calendar_date is not None:
        priority1.append(
            _target(
                "查看工作日历",
                "process",
                {"source": "production", "kind": "calendar", "month": calendar_date[:7], "date": calendar_date},
            )
        )

    if kind in ("incomplete", "unscheduled_overdue"):
        unplanned_ops = nav_facts.get("unplanned_op_refs") or ()
        deferred_ops = nav_facts.get("deferred_op_refs") or ()
        if use_candidate and run_ref and candidate_ref:
            first_op = deferred_ops[0] if deferred_ops else (unplanned_ops[0] if unplanned_ops else None)
            if first_op:
                priority1.append(
                    _target(
                        "查看未安排工序",
                        "gantt",
                        {
                            "run_ref": run_ref,
                            "candidate_ref": candidate_ref,
                            "operation_ref": first_op,
                            "candidate_tab": "unplanned",
                        },
                    )
                )
        if batch_ref:
            if deferred_ops:
                priority1.append(_target("查看批次与物料", "batches", {"entity_ref": batch_ref, "focus": "unready"}))
            else:
                priority4.append(_target("查看批次资料", "batches", {"entity_ref": batch_ref}))

    for focus in nav_facts["focuses"]:
        specific_gantt, generic_gantt, covered_key = _gantt_target_for_focus(
            focus, use_official=use_official, use_candidate=use_candidate, nav_context=nav_context
        )
        if specific_gantt is not None and covered_key is not None:
            priority2.append(specific_gantt)
            covered_gantt_keys.add(covered_key)
        elif generic_gantt is not None:
            priority3_raw.append(generic_gantt)
        priority2.extend(
            _resource_and_domain_targets(focus, carrier=carrier, batch_ref=batch_ref, nav_context=nav_context)
        )

    priority3 = [item for identity, item in priority3_raw if identity not in covered_gantt_keys]

    if kind == "actual_overdue":
        in_official_plan = nav_context.get("in_official_plan", True)
        if carrier != "trial" and in_official_plan and plan_ref and batch_ref:
            priority4.append(
                _target(
                    "在计划甘特查看批次",
                    "gantt",
                    {"plan_ref": plan_ref, "selected_batch_ref": batch_ref},
                    locate_board=True,
                )
            )
        if in_official_plan and plan_ref:
            plan_fg_label = (
                "查看现场实际甘特（整份计划）"
                if any(item["view"] == "fieldgantt" for item in priority2)
                else "查看现场实际甘特"
            )
            priority4.append(_target(plan_fg_label, "fieldgantt", {"plan_ref": plan_ref}))
        if not in_official_plan:
            priority4.append(_target("查看现场记录", "field", {}))
            if batch_ref:
                priority4.append(_target("查看批次资料", "batches", {"entity_ref": batch_ref}))

    if not (priority1 or priority2 or priority3 or priority4):
        if use_official and plan_ref and batch_ref and nav_context.get("in_official_plan", True):
            priority4.append(
                _target(
                    "在计划甘特查看批次",
                    "gantt",
                    {"plan_ref": plan_ref, "selected_batch_ref": batch_ref},
                    locate_board=True,
                )
            )
        if batch_ref:
            priority4.append(_target("查看批次资料", "batches", {"entity_ref": batch_ref}))

    return _dedupe_targets([*priority1, *priority2, *priority3, *priority4], limit=5)
