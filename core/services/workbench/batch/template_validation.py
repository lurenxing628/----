"""Validate raw template facts for an explicit batch operation refresh."""

from core.services.process.template_source import SOURCE_MESSAGES, TemplateSourceFacts
from core.services.process.workflow_state import project_part_workflow

from .projection import issue


def _inspect_source(facts, op_types):
    diagnostics = []
    # The single-template snapshot reads the part's active operations alone.
    rows = facts["PartOperations"]
    source_facts = TemplateSourceFacts(
        rows,
        facts["ExternalGroups"],
        facts["Suppliers"],
        facts["WorkbenchSupplierOpTypes"],
        facts["WorkbenchSupplierProfiles"],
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
    return diagnostics, rows, source_facts.groups if rows else {}


def inspect_template(facts, op_types):
    """Single-pass completeness evaluation over a ``single_template`` snapshot returning ``(status, rows, groups_by_id)``."""
    [part] = facts["Parts"]
    workflow = project_part_workflow(part)
    diagnostics, rows, groups = _inspect_source(facts, op_types)
    if not rows:
        diagnostics.insert(0, issue("尚未录入有效工序，请先完善工艺路线。"))
    elif not workflow["ready"]:
        stage = {"route": "工艺路线", "source": "工序归属", "hours": "工时定额"}[workflow["stage"]]
        diagnostics.append(issue("请先到工艺详情保存并确认" + stage + "。"))
    status = {**workflow, "operation_count": len(rows), "complete": not diagnostics, "diagnostics": diagnostics}
    return status, rows, groups


def template_status(facts, op_types):
    """The detail and replacement preview apply the same completeness policy."""
    return inspect_template(facts, op_types)[0]


def _missing(sequence, label):
    return [issue("工序 " + str(sequence) + " 的" + label + "未填写，请先补齐工艺。")]


def _internal_diagnostics(row):
    diagnostics = []
    for key, label in (("setup_hours", "换型工时"), ("unit_hours", "单件工时")):
        if row[key] is None:
            diagnostics.extend(_missing(row["seq"], label))
    return diagnostics


def _external_diagnostics(row, group):
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_days 非空；逐序周期只剩未填一种情况。
    if row["ext_days"] is not None:
        return []
    if group is not None and group["merge_mode"] == "merged":
        return []
    return _missing(row["seq"], "外协周期")
