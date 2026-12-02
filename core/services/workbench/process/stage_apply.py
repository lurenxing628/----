"""Complete per-operation choices and narrowly scoped hours persistence."""

from __future__ import annotations

from core.algorithm_contracts.value_domains import OPERATION_SOURCES
from core.models.resource_capabilities import active_capability_pairs, supports_source
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.template_hours import ProcessTemplateHours
from core.services.process.template_source import external_group_issues, group_suppliers_consistent
from core.services.process.workflow_state import reset_group_hours_confirmations
from data.repositories.external_group_repo import ExternalGroupRepository
from data.repositories.part_operation_repo import PartOperationRepository

from .zero_hours import require_zero_confirmation


def exact_operations(payload, operations):
    active = {row["ref"]: row for row in operations if row["status"] == "active"}
    if not active or set(active) != {row["ref"] for row in payload["operations"]}:
        raise WorkbenchCommandRejected("operation_set_mismatch", "必须完整提交当前有效工序，不能遗漏、重复或包含其他模板及停用工序。")
    return active


def _related(identities, ref, kind):
    # ``identities`` holds active identities alone: the template rows' own and the shared dictionaries' active ones.
    current = identities.get(ref)
    if current is None or current.kind != kind:
        raise WorkbenchCommandRejected("invalid_relation", "所选工种或供应商记录不存在、已失效，或者选错了类型。请刷新后重新选择。", 422)
    return current.entity_key


def supplier_index(references):
    """Each supplier row of ``references`` by id, with the ``inactive_reason`` of its profile, ``None`` for a supplier
    without one; source confirmations and default segments judge a supplier by it."""
    reasons = {row["supplier_id"]: row["inactive_reason"] for row in references["WorkbenchSupplierProfiles"]}
    return {row["supplier_id"]: dict(row, inactive_reason=reasons.get(row["supplier_id"]))
            for row in references["Suppliers"]}


def source_catalog(references):
    """The op types by id, the suppliers (``supplier_index``) and the active suppliers' capability pairs
    (``resource_capabilities.active_capability_pairs``) of ``references``, which source and outsourcing-stage
    confirmations judge their choices by."""
    types = {row["op_type_id"]: row for row in references["OpTypes"]}
    capabilities = active_capability_pairs(references["Suppliers"], references["WorkbenchSupplierOpTypes"])
    return types, supplier_index(references), capabilities


def require_supplier(operation, supplier_key, type_key, catalog):
    """Reject an outsourced ``operation``'s supplier ``supplier_key`` unless it is available and serves op type
    ``type_key``. Both name rows of the catalog's snapshot: the supplier an active identity, the op type an active
    identity or a stored operation's foreign key, ``None`` for an operation bound to no op type."""
    types, suppliers, capabilities = catalog
    supplier = suppliers[supplier_key]
    prefix = "工序 {} 的供应商 {}".format(operation["seq"], supplier["name"])
    path = "operations." + operation["ref"] + ".supplier_ref"
    if supplier["status"] != "active" or supplier["inactive_reason"] is not None:
        raise WorkbenchCommandRejected("supplier_unavailable", prefix + "未启用，请重新选择。", 422, fields=(path,))
    if type_key is None or not supports_source(types[type_key]["category"], "external"):
        raise WorkbenchCommandRejected("source_category_mismatch", "工序 {} 请先选定有效外协工种。".format(operation["seq"]), 422,
                                       fields=(path,))
    if (supplier_key, type_key) not in capabilities:
        raise WorkbenchCommandRejected("supplier_capability_mismatch", prefix + "不能承接" + types[type_key]["name"] + "，请改选承接此工种的供应商。", 422,
                                       fields=(path,))


def prepare_source(payload, operations, identities, *, catalog):
    active = exact_operations(payload, operations)
    types = catalog[0]
    changes = []
    for row in payload["operations"]:
        old = active[row["ref"]]
        type_key = _related(identities, row["op_type_ref"], "op_type")
        if row["source"] != "external" and not supports_source(types[type_key]["category"], row["source"]):
            raise WorkbenchCommandRejected("source_category_mismatch", "所选工种类别必须匹配本序归属，不能通过本序操作修改全局工种类别。", 422)
        supplier_key = None
        if row["source"] == "external":
            supplier_key = _related(identities, row["supplier_ref"], "supplier")
            require_supplier(old, supplier_key, type_key, catalog)
        values = (row["source"], type_key, supplier_key)
        if values != (old["source"], old["op_type_id"], old["supplier_id"]):
            changes.append(values + (old["id"],))
    return changes


def source_op_updates(changes, operations):
    """Build each changed operation's field-update dict once for both stage validation and persistence."""
    old_types = {op["id"]: op["op_type_id"] for op in operations}
    updates = {}
    for source, type_key, supplier, key in changes:
        fields = {
            "source": source,
            "op_type_id": type_key,
            "supplier_id": supplier,
            "source_confirmed_at": None,
            "hours_confirmed_at": None,
        }
        if old_types[key] != type_key:
            fields.update(setup_hours=None, unit_hours=None, ext_days=None)
        updates[key] = fields
    return updates


def apply_source_updates(conn, updates):
    repo = PartOperationRepository(conn)
    for key, fields in updates.items():
        repo.update_fields_by_id(key, fields)


def source_group_changes(changes, operations, groups, *, include_issues: bool):
    incoming = {row[3]: row[:3] for row in changes}
    affected, updates, by_group, affected_issues = [], [], {}, {}
    for row in operations:
        if row["status"] == "active" and row["ext_group_id"] is not None:
            by_group.setdefault(row["ext_group_id"], []).append(row)
    for group in groups:
        members = by_group.get(group["group_id"], [])
        if not members:
            continue
        values = [incoming.get(row["id"], (row["source"], row["op_type_id"], row["supplier_id"])) for row in members]
        if any(row[0] != "external" for row in values):
            affected.append(group)
            if include_issues:
                affected_issues[group["group_id"]] = external_group_issues(group, members)
        elif not group_suppliers_consistent(group, (row[2] for row in values)):
            raise WorkbenchCommandRejected("group_supplier_mismatch", "外协段 {} 至 {} 的供应商必须一致。请整段更换供应商，或先在工时定额页拆分外协段。".format(group["start_seq"], group["end_seq"]), 422,
                                           fields=tuple("operations." + row["ref"] + ".supplier_ref" for row in members))
        elif group["merge_mode"] == "merged" and group["supplier_id"] != values[0][2]:
            updates.append((group["group_id"], values[0][2]))
    return affected, updates, affected_issues


def _merged_hours_groups(payload, active, groups):
    active_groups = {row["ext_group_id"] for row in active.values() if row["ext_group_id"] is not None}
    merged = {row["ref"]: row for row in groups if row["group_id"] in active_groups and row["merge_mode"] == "merged"}
    if set(merged) != {row["ref"] for row in payload["groups"]}:
        raise WorkbenchCommandRejected("group_set_mismatch", "必须完整提供当前有效合并外协组的总周期，不能包含逐序组或其他组。")
    return merged


def _hours_fields(row, old, merged_keys):
    expected = {"ref", "setup_hours", "unit_hours"} if old["source"] == "internal" else {"ref", "external_days"}
    if old["source"] not in OPERATION_SOURCES or set(row) != expected:
        raise WorkbenchCommandRejected("hours_source_mismatch", "填的工时项要和这道工序已确认的归属对上。", 422)
    if old["source"] == "external" and old["ext_group_id"] in merged_keys:
        # The effective value is the group total. Preserve the member's prior value
        # as the starting point if the user later dissolves this stage.
        if row["external_days"] is not None and row["external_days"] != old["ext_days"]:
            raise WorkbenchCommandRejected("group_cycle_only", "工序 {} 使用整段外协周期，请修改外协段总周期；逐序旧周期不会参与当前排产。".format(old["seq"]), 422,
                                           fields=("operations." + old["ref"] + ".external_days",))
        return {}
    if "external_days" in row and row["external_days"] is None:
        raise WorkbenchCommandRejected("external_days_required", "不是合并组的外协工序必须填正数周期，不能留空。", 422,
                                       fields=("operations." + old["ref"] + ".external_days",))
    return {("ext_days" if key == "external_days" else key): value for key, value in row.items() if key != "ref"}


def prepare_hours(payload, operations, groups, *, workflow):
    """Each active operation's submitted hours and each merged group's changed total; whether an operation's hours
    changed is judged where they are written."""
    active = exact_operations(payload, operations)
    merged = _merged_hours_groups(payload, active, groups)
    merged_keys = {row["group_id"] for row in merged.values()}
    updates = [(active[row["ref"]], _hours_fields(row, active[row["ref"]], merged_keys)) for row in payload["operations"]]
    require_zero_confirmation([(active[row["ref"]], row) for row in payload["operations"]],
                              payload["confirm_zero_unit_hours"], workflow=workflow)
    group_updates = [(merged[row["ref"]], row["total_days"]) for row in payload["groups"]
                     if merged[row["ref"]]["total_days"] != row["total_days"]]
    return updates, group_updates


def revise_group_cycles(conn, group_updates, *, already_reset_parts):
    """Set each merged group's changed total cycle and reset its members' hours confirmations."""
    if not group_updates:
        return
    group_repo = ExternalGroupRepository(conn)
    for group, days in group_updates:
        group_repo.set_total_days(group["group_id"], days)
    reset_group_hours_confirmations(
        conn,
        [group["group_id"] for group, _days in group_updates],
        part_nos=[
            group["part_no"] for group, _days in group_updates if group["part_no"] not in already_reset_parts
        ],
    )


def hours_op_changes(updates):
    """Diff each operation's submitted hours once for both stage validation and persistence."""
    result = []
    for old, fields in updates:
        diff = {key: value for key, value in fields.items() if old[key] != value}
        if diff:
            result.append((old["id"], diff))
    return result


def apply_prepared_hours(conn, prepared, *, op_changes) -> None:
    updates, group_updates = prepared
    reset_parts = set()
    if op_changes:
        part_no = updates[0][0]["part_no"]
        ProcessTemplateHours(conn).apply_part_changes(part_no, op_changes)
        reset_parts.add(part_no)
    revise_group_cycles(conn, group_updates, already_reset_parts=reset_parts)
