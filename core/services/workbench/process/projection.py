"""Truthful template projection, with no inferred human confirmations."""

from core.services.process.template_source import SOURCE_MESSAGES


def supplier_columns(supplier, ref):
    """The supplier columns a projection reads of a row naming ``supplier``, the supplier's row with its active ``ref``;
    a row naming none joins ``None``. A named supplier is in the row's snapshot by its foreign key."""
    if supplier is None:
        return {"supplier_label": None, "supplier_ref": None}
    return {"supplier_label": supplier["name"], "supplier_ref": ref}


def issue(code, message):
    return {"code": code, "message": message}


def project_part_counts(row, *, active_count, internal_count, external_count, workflow):
    issues = []
    if not workflow["ready"]:
        stage = {"route": "请保存工艺路线。", "source": "请补齐并保存工序归属。", "hours": "请补齐并保存工时定额。"}
        issues.append(issue("workflow_pending", stage[workflow["stage"]]))
    return {
        "ref": row["ref"],
        "business_code": row["part_no"],
        "label": row["part_name"],
        "status": None,
        "fields": {name: row[name] for name in ("route_raw", "route_parsed", "remark")},
        "relationships": {
            "batch_count": row["batch_count"],
            "operation_count": active_count,
            "internal_count": internal_count,
            "external_count": external_count,
            "unclassified_count": active_count - internal_count - external_count,
        },
        "workflow": workflow,
        "issues": issues,
        "write_context": None,
    }


def project_part(row, operations, workflow):
    active = [op for op in operations if op["status"] == "active"]
    internal = sum(op["source"] == "internal" for op in active)
    external = sum(op["source"] == "external" for op in active)
    return project_part_counts(
        row,
        active_count=len(active),
        internal_count=internal,
        external_count=external,
        workflow=workflow,
    )


def _number(value, label, issues):
    # 标准工时与逐序外协周期的值域均由表约束保证，只剩没填一种情况。
    if value is None:
        issues.append(issue("value_missing", label + "未填写。"))
    return value


def _setup_and_unit_hours(row, source, issues):
    if source != "internal":
        return row["setup_hours"], row["unit_hours"]
    return (
        _number(row["setup_hours"], "换型工时", issues),
        _number(row["unit_hours"], "单件工时", issues),
    )


def project_external_days(row, source, group, issues):
    """The cycle an operation is scheduled by, shared between detail and route previews; ``group`` is the projection
    of the part's own external group the operation belongs to, ``None`` when there is none."""
    if group is not None and group["issues"]:
        issues.append(issue("external_group_invalid", "关联的外协组规则不合法，这道工序仍用自己的周期。请核对外协组的起止序、成员和周期。"))
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_days 非空。
    group_cycle = (source == "external" and row["status"] == "active" and group is not None
                   and group["merge_mode"] == "merged" and not group["issues"])
    # The scheduler uses the merged total even when a historical member value exists.
    if group_cycle:
        return None, "group"
    days = _number(row["ext_days"], "外协周期", issues) if source == "external" else row["ext_days"]
    return days, "operation" if days is not None else None


def project_operation(row, confirmation, source_facts, group):
    """``group`` is ``project_group`` of the stored group ``row`` names (``source_facts.group_of``), ``None`` when it
    names none; the stored group is judged and the projection shown."""
    issues = []
    source = row["source"]
    source_codes = {"source_missing": "source_unknown", "type_missing": "op_type_unbound",
                    "type_source_mismatch": "source_category_mismatch"}
    for code in source_facts.issues(row, type_name=row["op_type_label"], category=row["op_type_category"],
                                    group=source_facts.group_of(row)):
        public_code = source_codes.get(code, "external_" + code if code.startswith("group_") else code)
        issues.append(issue(public_code, "这道工序" + SOURCE_MESSAGES[code]))
    setup, unit = _setup_and_unit_hours(row, source, issues)
    days, days_source = project_external_days(row, source, group, issues)
    if source == "internal" and unit == 0 and confirmation["hours"]["state"] != "confirmed":
        issues.append(issue("zero_unit_hours_review", "单件工时为 0，排产只计算换型工时。"))
    return {"ref": row["ref"], "sequence": row["seq"], "label": row["op_type_name"],
            "source": source, "op_type_ref": row["op_type_ref"], "op_type_label": row["op_type_label"],
            "supplier_ref": row["supplier_ref"], "supplier_label": row["supplier_label"],
            "external_group_ref": row["external_group_ref"],
            "setup_hours": setup, "unit_hours": unit, "external_days": days, "external_days_source": days_source,
            "status": row["status"], "issues": issues,
            "confirmation": confirmation}


def project_group(row, issue_codes):
    issues = [issue("external_" + code, "这个外协组" + SOURCE_MESSAGES[code]) for code in issue_codes]
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_days 非空且合法。
    return {"ref": row["ref"], "start_sequence": row["start_seq"], "end_sequence": row["end_seq"],
            "merge_mode": row["merge_mode"], "total_days": row["total_days"], "supplier_ref": row["supplier_ref"],
            "supplier_label": row["supplier_label"], "remark": row["remark"], "issues": issues}
