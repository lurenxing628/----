"""批次详情里零件工艺模板的完整度：工时章与逐道缺项。"""

from core.services.process.template_source import SOURCE_MESSAGES, TemplateSourceFacts
from core.services.process.workflow_state import project_part_workflow

from .projection import issue
from .template_generation import WORKFLOW_STAGE_LABELS


def _source_diagnostics(facts, rows, op_types):
    diagnostics = []
    source_facts = TemplateSourceFacts(
        rows,
        facts["ExternalGroups"],
        facts["Suppliers"],
        facts["WorkbenchSupplierOpTypes"],
    )
    for row in rows:
        kind = None if row["op_type_id"] is None else op_types[row["op_type_id"]]
        group = source_facts.group_of(row)
        errors = source_facts.issues(
            row,
            type_name=kind["name"] if kind else None,
            category=kind["category"] if kind else None,
            group=group,
        )
        diagnostics.extend(issue("工序 " + str(row["seq"]) + " " + SOURCE_MESSAGES[code]) for code in errors)
        if row["source"] == "internal":
            diagnostics.extend(_internal_diagnostics(row))
        elif row["source"] == "external":
            diagnostics.extend(_external_diagnostics(row, group))
    return diagnostics


def template_status(facts, op_types):
    """批次详情的工艺完整度：在 ``single_template`` 快照上一次算出零件工时章与逐道缺项。"""
    [part] = facts["Parts"]
    workflow = project_part_workflow(part)
    # 单模板快照只读零件的现用工序。
    rows = facts["PartOperations"]
    if workflow["ready"] and rows:
        return {**workflow, "operation_count": len(rows), "diagnostics": []}
    diagnostics = _source_diagnostics(facts, rows, op_types)
    if not rows:
        diagnostics.insert(0, issue("尚未录入有效工序，请先完善工艺路线。"))
    elif not workflow["ready"]:
        diagnostics.append(issue("请先到工艺详情补齐并保存" + WORKFLOW_STAGE_LABELS[workflow["stage"]] + "。"))
    return {**workflow, "operation_count": len(rows), "diagnostics": diagnostics}


def _missing(sequence, label):
    return [issue("工序 " + str(sequence) + " 的" + label + "未填写，请先补齐工艺。")]


def _internal_diagnostics(row):
    diagnostics = []
    for key, label in (("setup_us", "换型工时"), ("unit_us", "单件工时")):
        if row[key] is None:
            diagnostics.extend(_missing(row["seq"], label))
    return diagnostics


def _external_diagnostics(row, group):
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_us 非空；逐序周期只剩未填一种情况。
    if row["ext_us"] is not None:
        return []
    if group is not None and group["merge_mode"] == "merged":
        return []
    return _missing(row["seq"], "外协周期")
