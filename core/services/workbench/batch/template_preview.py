"""同步规划的预检投影：逐道的现状与确认后的样子（待人选而没选的并列两种选择的结果）、设备人员指定的去向、外协段前后、
受影响用料与用料去处候选，以及人工选择与最终处置的计数。所有“确认后”的内容都由规划结论给出，页面照着展示。"""

from collections import Counter, defaultdict
from typing import Any, Dict, List

from core.models.duration import us_to_days
from core.models.external_context import group_from_context

from .projection import operation_durations
from .template_sync import DISPOSITIONS, carried_assignment, segment

#: 逐道说明：只有保留批次修改、待人选与删除需要说一句为什么。
_NOTES = {
    "keep": None,
    "keep_batch": "批次单独改过这道工序，工艺没变，保留批次的修改。",
    "replace": None,
    "choose": "工艺改了，批次也改过这道工序或改过数量，系统无法判明这道工序的值是不是有人手改过，请选择用新工艺还是保留批次现状。",
    "remove": "新工艺里已经没有这道工序，更新后删除。",
    "add": None,
}
_REMOVED_ASSIGNMENT = "这道工序更新后删除，原来的设备、人员指定随之去掉。"


def template_operation(prepared, projection, machine, operator) -> Dict[str, Any]:
    """一道现用模板工序按模板插入后的样子，与批次工序投影同形（字段是它的子集）；``machine``、``operator`` 是按模板
    替换时带上的原指定，不带时为空。"""
    row = prepared.row
    group = None if prepared.context is None else group_from_context(prepared.context)
    return {
        "sequence": row["seq"],
        "piece_id": None,
        "label": row["op_type_name"],
        "source": row["source"],
        # 合并外协段按整段周期排产，成员的逐序周期不生效，与批次工序投影同一口径。
        **operation_durations(
            row["setup_us"],
            row["unit_us"],
            None if group is not None and group["merge_mode"] == "merged" else row["ext_us"],
        ),
        "external_group": group,
        **projection.operation_resources(
            machine=machine, operator=operator, supplier=row["supplier_id"], op_type=row["op_type_id"]
        ),
    }


def segment_summary(members) -> List[Dict[str, Any]]:
    """``members`` 是 ``(工序号, 外协段, 是否待选择)``：按外协段归组，给出段的起止、合并方式、整段周期、已定下的成员工序号与
    要看这道工序的选择才落在这一段的成员工序号（都升序）。"""
    grouped = defaultdict(lambda: {False: [], True: []})
    for sequence, part, pending in members:
        if part is not None and part.group_ref is not None:
            grouped[part][pending].append(sequence)
    ordered = sorted(
        grouped.items(), key=lambda item: (item[0].start_sequence, item[0].end_sequence, item[0].group_ref)
    )
    return [
        {
            "start_sequence": part.start_sequence,
            "end_sequence": part.end_sequence,
            "merge_mode": part.merge_mode,
            "total_days": None if part.total_us is None else us_to_days(part.total_us),
            "member_sequences": sorted(sequences[False]),
            "pending_sequences": sorted(sequences[True]),
        }
        for part, sequences in ordered
    ]


def _after_members(step, disposition):
    """确认后这道工序落在哪个外协段：已定下的只有一处；待选择时两种选择落在同一段也就定了，落在不同段时两段都列为待选择。"""
    if disposition != "pending":
        return [(step.sequence, step.final_segment, False)]
    kept, used = segment(step.context), segment(step.template.context)
    if kept == used:
        return [(step.sequence, kept, False)]
    return [(step.sequence, kept, True), (step.sequence, used, True)]


def _assignment_handling(step, carried, disposition):
    if disposition == "kept":
        return "keep", None
    if disposition == "removed":
        return "clear", _REMOVED_ASSIGNMENT
    # 余下的是按模板替换与还没选的待人选工序，原指定都核对过能不能带到新工序。
    problem = carried[step.template_ref]
    if problem is None:
        return "keep", None
    if disposition == "replaced":
        return "clear", "原来指定的设备、人员不再适用：" + problem + "按新工艺替换后不带指定，更新后请重新指定。"
    return (
        "pending",
        "选“保留批次现状”时原来的设备、人员指定照旧；选“用新工艺”时不再适用：" + problem + "选用新工艺后请重新指定。",
    )


def _assignment(step, current, carried, disposition):
    """原来指定了设备或人员的工序，指定确认后的去向：保留、清除（带原因），或要看这道工序选哪种才定（待选择）。"""
    if not step.has_assignment:
        return None
    handling, message = _assignment_handling(step, carried, disposition)
    resources = current["resources"]
    return {
        "machine": resources["machine"],
        "operator": resources["operator"],
        "handling": handling,
        "message": message,
    }


def _change(step, batch, projection, carried):
    disposition = step.disposition
    current = None if step.row is None else projection.operation(batch, step.row)
    template = (
        template_operation(step.template, projection, *carried_assignment(step, carried))
        if disposition in ("replaced", "added", "pending")
        else None
    )
    return {
        "outcome": step.outcome,
        "choice": step.choice,
        "disposition": disposition,
        "sequence": step.sequence,
        "template_operation_ref": None if step.template is None else step.template_ref,
        "operation_ref": step.operation_ref,
        "before": current,
        "after": current if disposition == "kept" else template if disposition in ("replaced", "added") else None,
        "candidates": {"keep_batch": current, "use_template": template} if disposition == "pending" else None,
        "assignment": _assignment(step, current, carried, disposition),
        "message": _NOTES[step.outcome],
    }


def _material(move, names):
    requirement = move.requirement
    return {
        "row_key": move.row_key,
        "business_code": requirement["material_id"],
        "label": names[requirement["material_id"]],
        "sequence": move.source.existing["seq"],
        "handling": move.handling,
        "target_key": None if move.target is None else move.target.template_ref,
        "chosen": move.chosen,
    }


def sync_preview(plan, batch, projection, carried) -> Dict[str, Any]:
    """同步预检的逐道对照、计数、外协段前后、受影响用料与用料去处候选。``carried`` 按模板工序永久编号给出按模板替换或待选择、
    原来指定了设备或人员的工序的指定带不带得上：带得上为空，带不上为原因。"""
    steps = plan.steps
    changes = [_change(step, batch, projection, carried) for step in steps]
    dispositions = Counter(change["disposition"] for change in changes)
    return {
        "changes": changes,
        "choice_counts": {
            "total": sum(change["outcome"] == "choose" for change in changes),
            "pending": dispositions["pending"],
        },
        "disposition_counts": {disposition: dispositions[disposition] for disposition in DISPOSITIONS},
        "external_groups": {
            "before": segment_summary(
                (step.row["seq"], segment(step.context), False) for step in steps if step.row is not None
            ),
            "after": segment_summary(
                member
                for step, change in zip(steps, changes)
                if change["disposition"] != "removed"
                for member in _after_members(step, change["disposition"])
            ),
        },
        "materials": [_material(move, plan.material_names) for move in plan.moves],
        # 开工前用料的去处键为空，不在这张表里。
        "material_targets": [
            {"target_key": step.template_ref, "sequence": step.sequence, "label": step.label}
            for step in steps
            if step.template is not None
        ],
    }
