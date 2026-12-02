"""External groups that route and source confirmations dissolve, and the merged segments their defaults create.

``default_segments`` is the one default-grouping rule. Route plans apply it to the operations a route inserts or
rebinds as outsourced, source confirmations to the operations they newly outsource; both plan the segments from the
operations as they will be written, and a segment becomes a group row, with its id, only when it is written."""

from typing import Any, Dict, NamedTuple
from uuid import uuid4

from core.models.workbench_command import WorkbenchCommandRejected
from data.repositories.external_group_repo import ExternalGroupRepository
from data.repositories.part_operation_repo import PartOperationRepository


def effective_member_supplier(op, group):
    """成员离段前实际生效的供应商：merged 段认段头权威供应商，其余认本序供应商。"""
    return group["supplier_id"] if group["merge_mode"] == "merged" else op["supplier_id"]


def _detach_fields(op, group):
    """成员离开 ``group`` 时写的字段：清空所属段；解绑前的有效供应商与本序不同才一并写入。"""
    supplier_id = effective_member_supplier(op, group)
    return {"ext_group_id": None} if op["supplier_id"] == supplier_id else {"ext_group_id": None, "supplier_id": supplier_id}


def _write_detached(conn, detach_updates):
    """按工序号写各成员的离段字段，并清空本序归属与工时确认。"""
    op_repo = PartOperationRepository(conn)
    for op_id, fields in detach_updates.items():
        op_repo.update_fields_by_id(op_id, {**fields, "source_confirmed_at": None, "hours_confirmed_at": None})


def detach_group_members(conn, operations, *, groups_by_id):
    """先解绑离段或转段成员，保留其解绑前的有效供应商并清空本序归属与工时确认。"""
    _write_detached(conn, {op["id"]: _detach_fields(op, groups_by_id[op["ext_group_id"]]) for op in operations})


def update_merged_group_header(conn, group_id, changes, *, supplier_id, active_members):
    """更新 merged 段头并单向同步仍附着的活跃成员供应商。"""
    if changes:
        ExternalGroupRepository(conn).update(group_id, changes)
    op_repo = PartOperationRepository(conn)
    for op in active_members:
        if op["supplier_id"] != supplier_id:
            op_repo.update_fields_by_id(op["id"], {"supplier_id": supplier_id})


def attach_merged_group_members(conn, group_id, supplier_id, members):
    """按段头供应商挂接新成员到 merged 外协段，跳过同值供应商重复写。"""
    op_repo = PartOperationRepository(conn)
    for op_id, current_supplier in members:
        fields = {"ext_group_id": group_id}
        if current_supplier != supplier_id:
            fields["supplier_id"] = supplier_id
        op_repo.update_fields_by_id(op_id, fields)


def create_group(conn, part_no, start_seq, end_seq, supplier_id, total_days):
    """A new merged group spanning ``start_seq``..``end_seq``; returns the group id assigned now."""
    group_id = "WB-" + uuid4().hex
    ExternalGroupRepository(conn).create({"group_id": group_id, "part_no": part_no,
        "start_seq": start_seq, "end_seq": end_seq, "merge_mode": "merged",
        "total_days": total_days, "supplier_id": supplier_id})
    return group_id


def require_discarded(refs, groups):
    """A command that discards ``groups`` names exactly their refs: none left out, none extra."""
    if set(refs) != {group["ref"] for group in groups}:
        raise WorkbenchCommandRejected("group_discard_required", "受影响的外协组已经变了。请重新核对并勾选全部受影响的组，不要多选或漏选。")


class GroupDiscardPlan(NamedTuple):
    """What dissolving a route or source confirmation's affected groups writes: the groups by id, and by operation id
    each member's detach fields (``_detach_fields``)."""

    groups_by_id: Dict[str, Dict[str, Any]]
    detach_updates: Dict[int, Dict[str, Any]]


def plan_group_discard(groups, operations) -> GroupDiscardPlan:
    """The plan that dissolves ``groups``: every operation among ``operations`` in one of them leaves it."""
    groups_by_id = {group["group_id"]: group for group in groups}
    return GroupDiscardPlan(groups_by_id, {
        op["id"]: _detach_fields(op, groups_by_id[op["ext_group_id"]])
        for op in operations if op["ext_group_id"] in groups_by_id
    })


def discard_groups(conn, part_no, plan: GroupDiscardPlan):
    """Write ``plan``: detach each member first (preserving its effective supplier), then delete the groups."""
    _write_detached(conn, plan.detach_updates)
    group_repo = ExternalGroupRepository(conn)
    for group_id in plan.groups_by_id:
        group_repo.delete_for_part(part_no, group_id)


def default_catalog(suppliers, capabilities, policies):
    """What a default segment reads: of the op-type ``policies`` the op types whose default merge mode is merged, and
    the active suppliers' (supplier, op type) ``capabilities`` (``resource_capabilities.active_capability_pairs``),
    with each such supplier's default cycle from ``suppliers`` (``stage_apply.supplier_index``), by supplier id."""
    merged = {row["op_type_id"] for row in policies if row["default_merge_mode"] == "merged"}
    # 有承接能力就有启用的供应商行；它的默认周期由表约束定为必填且在 (0, 36500] 天，整段直接取这一个值。
    return merged, capabilities, {supplier: suppliers[supplier]["default_days"] for supplier, _op_type in capabilities}


def default_segments(sequences, candidates, *, catalog_reader):
    """The merged segments the defaults create among a part's active operations, ``sequences`` in route order as they
    will be written. ``candidates`` maps the sequence of each operation newly outsourced outside any group to its
    (op type, supplier); a segment is a run of consecutive candidates whose op type merges by default and whose one
    available supplier serves each of them, given as ``(sequences, supplier, total_days)`` with that supplier's
    default cycle. ``catalog_reader`` returns ``default_catalog`` and is called only when there is a candidate."""
    if not candidates:
        return ()
    merged, capabilities, default_days = catalog_reader()
    segments, run, run_supplier = [], [], None
    for seq in sequences:
        op_type, supplier = candidates.get(seq, (None, None))
        usable = op_type in merged and (supplier, op_type) in capabilities
        if run and (not usable or supplier != run_supplier):
            segments.append((tuple(run), run_supplier, default_days[run_supplier]))
            run = []
        if usable:
            if not run:
                run_supplier = supplier
            run.append(seq)
    if run:
        segments.append((tuple(run), run_supplier, default_days[run_supplier]))
    return tuple(segments)


def apply_default_segments(conn, part_no, segments, ids):
    """Create each of ``segments``' groups and attach its operations, ``ids`` mapping each sequence to its row id."""
    for sequences, supplier_id, total_days in segments:
        group_id = create_group(conn, part_no, sequences[0], sequences[-1], supplier_id, total_days)
        attach_merged_group_members(conn, group_id, supplier_id, [(ids[seq], supplier_id) for seq in sequences])
