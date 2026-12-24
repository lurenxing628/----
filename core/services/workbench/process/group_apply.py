"""Validate and apply explicit outsourcing-stage edits in the command transaction."""

from dataclasses import dataclass
from typing import Any, Dict, List, Tuple
from uuid import uuid4

from core.models.duration import us_to_days
from core.models.workbench_command import WorkbenchCommandRejected
from data.repositories.external_group_repo import ExternalGroupRepository

from .group_defaults import (
    attach_merged_group_members,
    detach_group_members,
    update_merged_group_header,
)
from .stage_apply import require_supplier


def _member_paths(row, field):
    return tuple("operations." + ref + "." + field for ref in row["operation_refs"])


def _members(row, active, positions):
    missing = set(row["operation_refs"]) - active.keys()
    if missing:
        raise WorkbenchCommandRejected(
            "group_member_invalid", "所选工序已停用、已删除或属于其他零件。请刷新合并外协组。", 422
        )
    members = sorted((active[ref] for ref in row["operation_refs"]), key=lambda op: op["seq"])
    span = positions[members[-1]["ref"]] - positions[members[0]["ref"]] + 1
    if span != len(members) or any(op["source"] != "external" for op in members):
        raise WorkbenchCommandRejected(
            "group_not_contiguous",
            "同一次外协必须是路线中连续的外协工序，不能跳过自制工序或其他工序。请分别建立合并外协组。",
            422,
            fields=_member_paths(row, "external_group_ref"),
        )
    if len({op["supplier_id"] for op in members}) > 1:
        raise WorkbenchCommandRejected(
            "group_supplier_mismatch",
            "所选工序当前分属不同供应商，请先在归属页核对为同一家供应商，再合并成组。",
            422,
            fields=_member_paths(row, "supplier_ref"),
        )
    return members


def _prepare_group(row, members, old, replaced, identities, catalog):
    if any(op["ext_group_id"] is not None and op["ext_group_id"] not in replaced for op in members):
        raise WorkbenchCommandRejected(
            "group_overlap",
            "所选工序仍属于其他合并外协组。请先调整或解除原组，不能覆盖其他组。",
            422,
            fields=_member_paths(row, "external_group_ref"),
        )
    supplier = identities.get(row["supplier_ref"])
    if supplier is None or supplier.kind != "supplier":
        raise WorkbenchCommandRejected("invalid_relation", "所选供应商已失效，请重新选择。", 422)
    for member in members:
        require_supplier(member, supplier.entity_key, member["op_type_id"], catalog)
    return {"old": old, "members": members, "supplier_id": supplier.entity_key, "total_us": row["total_us"]}


def prepare_groups(payload, operations, groups, identities, *, catalog):
    active = {row["ref"]: row for row in operations if row["status"] == "active"}
    positions = {row["ref"]: index for index, row in enumerate(sorted(active.values(), key=lambda op: op["seq"]))}
    stored = {row["ref"]: row for row in groups}
    touched = {row["ref"] for row in payload["groups"] if row["ref"] is not None} | set(payload["discard_group_refs"])
    if touched - set(stored):
        raise WorkbenchCommandRejected(
            "group_invalid", "要修改或解除的合并外协组已删除或属于其他零件。请刷新后重新选择。", 422
        )
    replaced = {stored[ref]["group_id"] for ref in touched}
    prepared = []
    for row in payload["groups"]:
        members = _members(row, active, positions)
        prepared.append(_prepare_group(row, members, stored.get(row["ref"]), replaced, identities, catalog))
    return prepared, [stored[ref] for ref in payload["discard_group_refs"]]


def active_group_members(operations):
    """按外协段编号建立一次活跃成员索引，供预检差异与确认写入共享。"""
    by_group = {}
    for op in operations:
        if op["status"] == "active" and op["ext_group_id"] is not None:
            by_group.setdefault(op["ext_group_id"], []).append(op)
    return by_group


def group_changes(prepared, discarded, *, names, by_group):
    """The groups a save changes, creates or discards, each as its review shows it before and after; a segment's
    cycle is compared in microseconds and shown in days."""

    def summary(group, members, supplier_id, total_us):
        label = names.get(supplier_id)
        mismatched = [row for row in members if group and row["supplier_id"] != supplier_id]
        if mismatched:
            label = (
                (label or "未选供应商")
                + "；"
                + "、".join(
                    "工序 {} 当前供应商 {}".format(
                        row["seq"], names.get(row["supplier_id"]) or row["supplier_id"] or "未选"
                    )
                    for row in mismatched
                )
            )
        return {
            "operation_refs": [row["ref"] for row in members],
            "sequences": [row["seq"] for row in members],
            "supplier_id": supplier_id,
            "supplier_label": label,
            "total_us": total_us,
            "merge_mode": group["merge_mode"] if group else "merged",
        }

    def before(group):
        members = by_group.get(group["group_id"], [])
        return summary(group, members, group["supplier_id"], group["total_us"])

    def shown(value):
        if value is not None:
            cycle = value.pop("total_us")
            value["total_days"] = None if cycle is None else us_to_days(cycle)
        return value

    changes = []
    for item in prepared:
        old = item["old"]
        previous = before(old) if old else None
        after = summary(None, item["members"], item["supplier_id"], item["total_us"])
        if previous != after:
            changes.append(
                {
                    "ref": old["ref"] if old else None,
                    "action": "update" if old else "create",
                    "before": shown(previous),
                    "after": shown(after),
                }
            )
    changes.extend(
        {"ref": group["ref"], "action": "discard", "before": shown(before(group)), "after": None} for group in discarded
    )
    return changes


@dataclass(frozen=True)
class GroupsWritePlan:
    """外协段改动的完整最终写计划。"""

    departing: List[Dict[str, Any]]
    groups_by_id: Dict[str, Dict[str, Any]]
    discarded: List[Dict[str, Any]]
    header_updates: List[Tuple[str, Dict[str, Any], Any, List[Dict[str, Any]]]]
    created_groups: List[Dict[str, Any]]
    attachments: List[Tuple[str, Any, List[Tuple[int, Any]]]]


def plan_groups_write(part_no, prepared, discarded, operations, *, changes):
    if not changes:
        return None
    changed_refs = {row["ref"] for row in changes if row["action"] == "update"}
    discarded_ids = {group["group_id"] for group in discarded}
    updated_items = [item for item in prepared if item["old"] is not None and item["old"]["ref"] in changed_refs]
    created_items = [item for item in prepared if item["old"] is None]
    updated_ids = {item["old"]["group_id"] for item in updated_items}
    retained_ids_by_group = {
        item["old"]["group_id"]: {
            member["id"] for member in item["members"] if member["ext_group_id"] == item["old"]["group_id"]
        }
        for item in updated_items
    }
    groups_by_id = {group["group_id"]: group for group in discarded}
    groups_by_id.update({item["old"]["group_id"]: item["old"] for item in updated_items})

    departing = [
        op
        for op in operations
        if op["ext_group_id"] in discarded_ids
        or (op["ext_group_id"] in updated_ids and op["id"] not in retained_ids_by_group[op["ext_group_id"]])
    ]

    header_updates: List[Tuple[str, Dict[str, Any], Any, List[Dict[str, Any]]]] = []
    attachments: List[Tuple[str, Any, List[Tuple[int, Any]]]] = []
    for item in updated_items:
        old, members = item["old"], item["members"]
        group_id = old["group_id"]
        fields = {
            "start_seq": members[0]["seq"],
            "end_seq": members[-1]["seq"],
            "merge_mode": "merged",
            "total_us": item["total_us"],
            "supplier_id": item["supplier_id"],
        }
        header_changes = {key: value for key, value in fields.items() if old[key] != value}
        retained_members = [op for op in members if op["id"] in retained_ids_by_group[group_id]]
        header_updates.append((group_id, header_changes, item["supplier_id"], retained_members))
        added = [(op["id"], op["supplier_id"]) for op in members if op["id"] not in retained_ids_by_group[group_id]]
        if added:
            attachments.append((group_id, item["supplier_id"], added))

    created_groups: List[Dict[str, Any]] = []
    for item in created_items:
        members = item["members"]
        group_id = "WB-" + uuid4().hex
        created_groups.append(
            {
                "group_id": group_id,
                "part_no": part_no,
                "start_seq": members[0]["seq"],
                "end_seq": members[-1]["seq"],
                "merge_mode": "merged",
                "total_us": item["total_us"],
                "supplier_id": item["supplier_id"],
            }
        )
        added = [(op["id"], op["supplier_id"]) for op in members]
        attachments.append((group_id, item["supplier_id"], added))

    return GroupsWritePlan(
        departing=departing,
        groups_by_id=groups_by_id,
        discarded=list(discarded),
        header_updates=header_updates,
        created_groups=created_groups,
        attachments=attachments,
    )


def apply_groups_plan(conn, part_no, plan: GroupsWritePlan) -> None:
    group_repo = ExternalGroupRepository(conn)
    # 1. 先解绑离段/转段成员并保留其解绑前有效供应商，再删已解除的段头。
    detach_group_members(conn, plan.departing, groups_by_id=plan.groups_by_id)
    for group in plan.discarded:
        group_repo.delete_for_part(part_no, group["group_id"])
    # 2. 更新保留段头并单向同步仍附着的活跃 merged 成员供应商；新建段头。
    for group_id, header_changes, supplier_id, retained_members in plan.header_updates:
        update_merged_group_header(
            conn, group_id, header_changes, supplier_id=supplier_id, active_members=retained_members
        )
    for group_row in plan.created_groups:
        group_repo.create(group_row)
    # 3. 按段头供应商挂接新成员（仅不同值时写供应商）。
    for group_id, supplier_id, added_members in plan.attachments:
        attach_merged_group_members(conn, group_id, supplier_id, added_members)
