"""Truthful template projection from stored facts and settled workflow stamps; stored microseconds are shown in
hours (setup, unit) and natural days (cycles)."""

from core.models.duration import us_to_days, us_to_hours
from core.services.process.template_source import PENDING_CODES, SOURCE_MESSAGES

#: The public code of each source issue whose public name differs from its diagnosis code.
_SOURCE_CODES = {
    "source_missing": "source_unknown",
    "type_missing": "op_type_unbound",
    "type_source_mismatch": "source_category_mismatch",
}


def supplier_columns(supplier, ref):
    """The supplier columns a projection reads of a row naming ``supplier``, the supplier's row with its active ``ref``;
    a row naming none joins ``None``. A named supplier is in the row's snapshot by its foreign key."""
    if supplier is None:
        return {"supplier_label": None, "supplier_ref": None}
    return {"supplier_label": supplier["name"], "supplier_ref": ref}


def issue(code, message):
    return {"code": code, "message": message}


def source_issue_rows(codes):
    """The public issues of an operation's source diagnosis ``codes`` (``TemplateSourceFacts.issues``), shared by the
    detail and the route previews of a retained operation."""
    return [
        issue(
            _SOURCE_CODES.get(code, "external_" + code if code.startswith("group_") else code),
            "这道工序" + SOURCE_MESSAGES[code],
        )
        for code in codes
    ]


def operation_counts(active, pending):
    """The counts a part's ``active`` operations give its list row and detail: how many there are, in house and
    outsourced, and how many wait for each choice, ``pending`` being the choice each of them still waits for
    (``SupplierAvailability.pending``, ``None`` for none)."""
    counts = dict.fromkeys(PENDING_CODES, 0)
    for choice in pending:
        if choice is not None:
            counts[choice["code"]] += 1
    return {
        "operation_count": len(active),
        "internal_count": sum(op["source"] == "internal" for op in active),
        "external_count": sum(op["source"] == "external" for op in active),
        "pending_counts": counts,
    }


def project_part_counts(row, *, batch_count, counts, workflow):
    """A part's list and detail entity: ``counts`` are its ``operation_counts`` and ``batch_count`` how many batches
    use it, which is shown alone: no process ticket binds it."""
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
        "relationships": {"batch_count": batch_count, **counts},
        "workflow": workflow,
        "issues": issues,
        "write_context": None,
    }


def _number(value, label, issues):
    # 标准工时与逐序外协周期的值域均由表约束保证，只剩没填一种情况。
    if value is None:
        issues.append(issue("value_missing", label + "未填写。"))
    return value


def _setup_and_unit_us(row, source, issues):
    if source != "internal":
        return row["setup_us"], row["unit_us"]
    return (
        _number(row["setup_us"], "换型工时", issues),
        _number(row["unit_us"], "单件工时", issues),
    )


def project_external_days(row, source, group, issues):
    """The cycle in days an operation is scheduled by, shared between detail and route previews; ``group`` is the
    projection of the part's own external group the operation belongs to, ``None`` when there is none."""
    if group is not None and group["issues"]:
        issues.append(
            issue(
                "external_group_invalid",
                "关联的外协组规则不合法，这道工序仍用自己的周期。请核对外协组的起止序、成员和周期。",
            )
        )
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_us 非空。
    group_cycle = (
        source == "external"
        and row["status"] == "active"
        and group is not None
        and group["merge_mode"] == "merged"
        and not group["issues"]
    )
    # The scheduler uses the merged total even when a historical member value exists.
    if group_cycle:
        return None, "group"
    ext_us = _number(row["ext_us"], "外协周期", issues) if source == "external" else row["ext_us"]
    return (None, None) if ext_us is None else (us_to_days(ext_us), "operation")


def project_operation(row, confirmation, source_facts, group, pending):
    """``group`` is ``project_group`` of the stored group ``row`` names (``source_facts.group_of``), ``None`` when it
    names none; the stored group is judged and the projection shown. ``pending`` is the choice the operation still
    waits for (``SupplierAvailability.pending``), ``None`` when it waits for none. A deleted operation is history: it
    shows its stored values, and the issues of the current template, like the choices it waits for, belong to the
    active operations alone, so it has none."""
    source = row["source"]
    if row["status"] == "active":
        issues = source_issue_rows(
            source_facts.issues(
                row, type_name=row["op_type_label"], category=row["op_type_category"], group=source_facts.group_of(row)
            )
        )
        setup, unit = _setup_and_unit_us(row, source, issues)
        days, days_source = project_external_days(row, source, group, issues)
    else:
        issues, setup, unit = [], row["setup_us"], row["unit_us"]
        days, days_source = (None, None) if row["ext_us"] is None else (us_to_days(row["ext_us"]), "operation")
    return {
        "ref": row["ref"],
        "sequence": row["seq"],
        "label": row["op_type_name"],
        "source": source,
        "op_type_ref": row["op_type_ref"],
        "op_type_label": row["op_type_label"],
        "op_type_category": row["op_type_category"],
        "supplier_ref": row["supplier_ref"],
        "supplier_label": row["supplier_label"],
        "external_group_ref": row["external_group_ref"],
        "setup_hours": None if setup is None else us_to_hours(setup),
        "unit_hours": None if unit is None else us_to_hours(unit),
        "external_days": days,
        "external_days_source": days_source,
        "status": row["status"],
        "issues": issues,
        "pending": pending,
        "confirmation": confirmation,
    }


def project_group(row, issue_codes):
    issues = [issue("external_" + code, "这个外协组" + SOURCE_MESSAGES[code]) for code in issue_codes]
    # ExternalGroups 的 CHECK 保证 merge_mode='merged' 时 total_us 非空且合法。
    return {
        "ref": row["ref"],
        "start_sequence": row["start_seq"],
        "end_sequence": row["end_seq"],
        "merge_mode": row["merge_mode"],
        "total_days": None if row["total_us"] is None else us_to_days(row["total_us"]),
        "supplier_ref": row["supplier_ref"],
        "supplier_label": row["supplier_label"],
        "remark": row["remark"],
        "issues": issues,
    }


def project_created_group(sequences, supplier_label, total_us):
    """A merged segment a save's defaults create (``group_defaults.default_segments``), as its preview shows it."""
    return {
        "start_sequence": sequences[0],
        "end_sequence": sequences[-1],
        "supplier_label": supplier_label,
        "total_days": us_to_days(total_us),
    }
