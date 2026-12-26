"""Complete process exports; selection never depends on the visible page."""

from core.models.duration import us_to_days, us_to_hours
from core.models.process_route_text import export_route_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_file import file_columns
from core.services.workbench.facts.table_cells import text_cell

from .file_hours_values import effective_op_type_name
from .file_writer import encode_export_row


def count_process_export_rows(kind, parts, facts, file_format, *, op_type_names):
    """Preflight the same cell encoding as download, without building a workbook."""
    columns = file_columns(kind)
    count = 0
    for count, row in enumerate(process_export_rows(kind, parts, facts, op_type_names=op_type_names), 1):
        encode_export_row(columns, row, count + 1, file_format)
    return count


def select_export_parts(scope, selection, refs, request):
    """The export's current parts, explicit refs in their order else ``request``'s matching rows, and the template
    rows they are exported from; the selection was admitted at preflight.

    A detail export reads its scope's own closure, and exporting every part reads the whole catalog once; an explicit
    or filtered list export reads the closure of just the parts it selects."""
    if scope.part_ref is not None:
        for ref in refs:
            scope.identity_of(ref)
        facts = scope.raw_facts()
    elif refs is None and selection == "all":
        facts = scope.raw_facts()
        return sorted(facts.parts, key=lambda row: (text_cell(row["part_no"]).order, row["ref"])), facts
    elif refs is None:
        matched = scope.matching_part_identities(request)
        refs = [row["ref"] for row in matched]
        facts = scope.closure_facts([row["part_no"] for row in matched])
    else:
        identities = scope.reader.identities.map_by_refs(refs)
        codes = []
        for ref in refs:
            identity = identities.get(ref)
            if identity is None or identity.kind != "part" or not identity.active:
                raise WorkbenchCommandRejected("entity_not_found", "这个零件已经不在了。请刷新列表后重新选择。", 404)
            codes.append(identity.entity_key)
        facts = scope.closure_facts(codes)
    # Each selected ref is an active part identity, whose closure holds its part row under that same ref.
    parts = {row["ref"]: row for row in facts.parts}
    return [parts[ref] for ref in refs], facts


def process_export_rows(kind, parts, facts, *, op_type_names):
    grouped = {}
    for row in facts.operations:
        if row["status"] == "active":
            grouped.setdefault(row["part_no"], []).append(row)
    if kind == "route":
        for part in parts:
            operations = sorted(grouped.get(part["part_no"], []), key=lambda row: row["seq"])
            raw = export_route_text(operations, part)
            yield {
                "business_code": part["part_no"],
                "label": part["part_name"],
                "route_raw": raw,
                "remark": part["remark"],
            }
        return
    groups = {row["group_id"]: row for row in facts.groups}
    for part in parts:
        written_groups = set()
        for row in sorted(grouped.get(part["part_no"], []), key=lambda row: row["seq"]):
            exported = _hours_export_row(part["part_no"], row, groups, op_type_names)
            if row["ext_group_id"] in written_groups:
                del exported["group_total_days"]
            elif exported["group_total_days"] is not None:
                written_groups.add(row["ext_group_id"])
            # Missing values are incomplete work, not requests to clear them on re-import.
            yield {key: value for key, value in exported.items() if value is not None}


def _shown(convert, us):
    return None if us is None else convert(us)


def _hours_export_row(part_no, row, groups, op_type_names):
    """One operation's hours row, in hours and days like the import reads them back."""
    internal = row["source"] == "internal"
    exported = {
        "business_code": part_no,
        "sequence": row["seq"],
        "op_type_name": effective_op_type_name(row, op_type_names),
        "source": row["source"],
        "setup_hours": _shown(us_to_hours, row["setup_us"]) if internal else None,
        "unit_hours": _shown(us_to_hours, row["unit_us"]) if internal else None,
        "external_days": _shown(us_to_days, row["ext_us"]) if row["source"] == "external" else None,
        "group_start": None,
        "group_end": None,
        "group_total_days": None,
    }
    if row["ext_group_id"] is not None:
        # 复合外键把工序所在外协组留在本零件闭包里。
        group = groups[row["ext_group_id"]]
        exported.update(group_start=group["start_seq"], group_end=group["end_seq"])
        if group["merge_mode"] == "merged":
            # 合并外协组按整段周期排产，成员保留的逐序旧周期不生效（可能是未清理的旧值），不导出。
            exported.update(external_days=None, group_total_days=us_to_days(group["total_us"]))
    return exported
