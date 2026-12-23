"""Bulk process supplier reassignment inside the caller's read snapshot and command transaction.

preview_reassign(refs, *, from_supplier_ref, to_supplier_ref, scope) -> SupplierReassignPreview
    Read-only inside the caller's read snapshot. Reads the closure of the explicit part refs through a
    ``ProcessFactScope`` and matches its active outsourced operations and merged external groups currently
    assigned to the source supplier, checking whether the target supplier is available and capable of every
    required work type. The preview state is that scope's fingerprint, binding the closure and the two
    suppliers' rows, profiles and capabilities the decision read.

confirm_reassign(preview, *, now) -> WorkbenchCommandOutcome
    Runs inside the host's BEGIN IMMEDIATE transaction, recomputes current facts and compares the
    entire preview document via preview.check_current, updates eligible merged groups (preserving
    total_us) and standalone outsourced operations (preserving ext_us), and settles workflow
    confirmation stamps once for every actually updated part. Existing batches and their frozen
    BatchExternalContexts are never touched. The first response, the stored receipt and every replay carry the
    same scalar facts: the preview summary counts and how many parts and operations were reassigned.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple, Union

from core.models.duration import us_to_days
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_process_supplier_reassign import (
    REASSIGN_OPERATION,
    SupplierReassignPreview,
    normalize_reassign_supplier_input,
)
from core.models.workbench_process_table_query import wire_process_scope
from core.services.process.workflow_settlement import settle_part_workflows
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .group_defaults import update_merged_group_header
from .queries import WorkbenchProcessQueryService


@dataclass(frozen=True)
class _MergedGroupTarget:
    part_no: str
    group_id: str
    active_members: Tuple[Dict[str, Any], ...]


@dataclass(frozen=True)
class _OperationTarget:
    part_no: str
    op_id: int


_ReassignTarget = Union[_MergedGroupTarget, _OperationTarget]


@dataclass(frozen=True)
class _PreparedReassign:
    to_supplier_id: str
    targets: Tuple[_ReassignTarget, ...]


def _active_identity(
    identities: Mapping[str, WorkbenchEntityIdentity], ref: str, kind: str
) -> Optional[WorkbenchEntityIdentity]:
    """``ref`` 在本次解析结果里指向的在用 ``kind`` 身份；所选引用已不存在、已退役或不是这类资料时为 ``None``。"""
    identity = identities.get(ref)
    return identity if identity is not None and identity.kind == kind and identity.active else None


def _supplier_references(catalog: Mapping[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """改派判定读到的两家供应商的行、停用原因与承接工种，按主键排好，供工艺事实范围的指纹绑定。"""
    return {
        "Suppliers": sorted(catalog["Suppliers"], key=lambda row: row["supplier_id"]),
        "WorkbenchSupplierProfiles": sorted(catalog["WorkbenchSupplierProfiles"], key=lambda row: row["supplier_id"]),
        "WorkbenchSupplierOpTypes": sorted(
            catalog["WorkbenchSupplierOpTypes"], key=lambda row: (row["supplier_id"], row["op_type_id"])
        ),
    }


_MISSING_PART_DISPLAY = dict.fromkeys(
    (
        "business_code",
        "label",
        "scope_kind",
        "sequence",
        "start_sequence",
        "end_sequence",
        "op_type_label",
        "kept_days",
        "new_supplier_default_days",
    )
)


def _missing_part_row(row_number: int, ref: str) -> Dict[str, Any]:
    """所选零件已不存在的被拒行：只有行号、所选引用和原因，展示列都空着。"""
    return {
        "row": row_number,
        "entity_ref": ref,
        **_MISSING_PART_DISPLAY,
        "result": "rejected",
        "reason": "零件已不存在，请返回列表重新选择。",
    }


def _preview_row(
    row_number: int,
    ref: str,
    part: Mapping[str, Any],
    *,
    scope_kind: str,
    sequence: Optional[int],
    start_sequence: Optional[int],
    end_sequence: Optional[int],
    op_type_label: str,
    kept_days: Any,
    new_supplier_default_days: Any,
    result: str,
    reason: Optional[str],
) -> Dict[str, Any]:
    """一道逐序外协工序（``sequence``）或一个合并外协段（``start_sequence``～``end_sequence``）的预检行。"""
    return {
        "row": row_number,
        "entity_ref": ref,
        "business_code": part["part_no"],
        "label": part["part_name"],
        "scope_kind": scope_kind,
        "sequence": sequence,
        "start_sequence": start_sequence,
        "end_sequence": end_sequence,
        "op_type_label": op_type_label,
        "kept_days": kept_days,
        "new_supplier_default_days": new_supplier_default_days,
        "result": result,
        "reason": reason,
    }


class WorkbenchProcessSupplierReassignService:
    def __init__(self, conn):
        self.conn = conn

    def _require_transaction(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("批量改派供应商预检和确认必须在外层工作台事务中执行。")

    def preview_reassign(
        self,
        refs: Any,
        *,
        from_supplier_ref: Any,
        to_supplier_ref: Any,
        scope: Any,
    ) -> SupplierReassignPreview:
        self._require_transaction()
        admitted = normalize_reassign_supplier_input(refs, from_supplier_ref, to_supplier_ref)
        request = {
            "refs": list(admitted.refs),
            "from_supplier_ref": admitted.from_supplier_ref,
            "to_supplier_ref": admitted.to_supplier_ref,
            "scope": wire_process_scope(scope),
        }
        preview, _ = self._prepare_reassign(request)
        return preview

    def confirm_reassign(self, preview: SupplierReassignPreview, *, now: datetime) -> WorkbenchCommandOutcome:
        self._require_transaction()
        stored_request = preview.as_dict()["request"]
        base_request = {key: stored_request[key] for key in ("refs", "from_supplier_ref", "to_supplier_ref", "scope")}
        current, plan = self._prepare_reassign(base_request)
        body = preview.check_current(current)

        op_repo = PartOperationRepository(self.conn)
        updated_operation_count = 0
        for target in plan.targets:
            if isinstance(target, _MergedGroupTarget):
                update_merged_group_header(
                    self.conn,
                    target.group_id,
                    {"supplier_id": plan.to_supplier_id},
                    supplier_id=plan.to_supplier_id,
                    active_members=target.active_members,
                )
                updated_operation_count += len(target.active_members)
            else:
                op_repo.update_fields_by_id(target.op_id, {"supplier_id": plan.to_supplier_id})
                updated_operation_count += 1

        updated_part_nos = {target.part_no for target in plan.targets}
        settle_part_workflows(self.conn, updated_part_nos, now=now)

        data = {
            "summary": body["summary"],
            "updated_part_count": len(updated_part_nos),
            "updated_operation_count": updated_operation_count,
        }
        return WorkbenchCommandOutcome("committed" if updated_operation_count else "unchanged", data)

    def _prepare_reassign(self, request: Dict[str, Any]) -> Tuple[SupplierReassignPreview, _PreparedReassign]:
        """预检与确认共用的一次规划：所选零件经工艺事实范围读闭包，预检状态由同一个范围的指纹绑定这份闭包和改派
        判定读到的两家供应商资料。"""
        refs: List[str] = request["refs"]
        from_ref: str = request["from_supplier_ref"]
        to_ref: str = request["to_supplier_ref"]

        identities = WorkbenchIdentityRepository(self.conn).map_by_refs([*refs, from_ref, to_ref])
        from_identity = _active_identity(identities, from_ref, "supplier")
        if from_identity is None:
            raise WorkbenchCommandRejected(
                "entity_not_found",
                "原供应商已不存在，请刷新后重新选择。",
                404,
                fields=("from_supplier_ref",),
            )
        to_identity = _active_identity(identities, to_ref, "supplier")
        if to_identity is None:
            raise WorkbenchCommandRejected(
                "entity_not_found",
                "新供应商已不存在，请刷新后重新选择。",
                404,
                fields=("to_supplier_ref",),
            )
        from_id, to_id = from_identity.entity_key, to_identity.entity_key
        part_identities = {ref: _active_identity(identities, ref, "part") for ref in refs}

        reader = WorkbenchProcessQueryService(self.conn)
        with reader.read_snapshot(
            part_codes=(identity.entity_key for identity in part_identities.values() if identity is not None)
        ) as scope:
            raw = scope.raw_facts()
            parts_by_code = {row["part_no"]: row for row in raw.parts}
            active_ops_by_part: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            members_by_group: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            groups_by_id = {row["group_id"]: row for row in raw.groups}
            op_type_ids: Set[str] = set()

            for op in raw.operations:
                if op["status"] != "active":
                    continue
                active_ops_by_part[op["part_no"]].append(op)
                group_id = op["ext_group_id"]
                if group_id is not None:
                    members_by_group[group_id].append(op)
                group = None if group_id is None else groups_by_id[group_id]
                in_matched_merged = (
                    group is not None and group["merge_mode"] == "merged" and group["supplier_id"] == from_id
                )
                is_matched_standalone = (
                    (group is None or group["merge_mode"] != "merged")
                    and op["source"] == "external"
                    and op["supplier_id"] == from_id
                )
                if in_matched_merged or is_matched_standalone:
                    op_type_ids.add(op["op_type_id"])

            catalog = scope.repo.catalog_rows_by_ids(op_type_ids, [from_id, to_id])
            state = scope.state_fingerprint(shared_dictionaries=_supplier_references(catalog))

        suppliers_by_id = {row["supplier_id"]: row for row in catalog["Suppliers"]}
        profiles_by_id = {row["supplier_id"]: row for row in catalog["WorkbenchSupplierProfiles"]}
        to_supplier = suppliers_by_id[to_id]
        to_profile = profiles_by_id.get(to_id)
        if to_supplier["status"] != "active" or (to_profile is not None and to_profile["inactive_reason"] is not None):
            raise WorkbenchCommandRejected(
                "constraint_conflict",
                "新供应商当前不可用，不能改派给它。请改选其他可用供应商。",
                409,
                fields=("to_supplier_ref",),
            )
        to_capabilities = {
            row["op_type_id"] for row in catalog["WorkbenchSupplierOpTypes"] if row["supplier_id"] == to_id
        }
        to_name: str = to_supplier["name"]
        to_default_days = us_to_days(to_supplier["default_ext_us"])
        op_type_names = {row["op_type_id"]: row["name"] for row in catalog["OpTypes"]}

        rows: List[Dict[str, Any]] = []
        targets: List[_ReassignTarget] = []

        for ref, identity in part_identities.items():
            if identity is None:
                rows.append(_missing_part_row(len(rows) + 1, ref))
                continue
            part = parts_by_code[identity.entity_key]
            part_no = part["part_no"]
            seen_groups: Set[str] = set()

            for op in active_ops_by_part[part_no]:
                group_id = op["ext_group_id"]
                group = None if group_id is None else groups_by_id[group_id]
                if group is not None and group["merge_mode"] == "merged":
                    if group["supplier_id"] != from_id or group_id in seen_groups:
                        continue
                    seen_groups.add(group_id)
                    active_members = tuple(members_by_group[group_id])
                    group_labels = "、".join(
                        dict.fromkeys(op_type_names[member["op_type_id"]] for member in active_members)
                    )
                    blocked = [
                        f"第{member['seq']}序（{op_type_names[member['op_type_id']]}）"
                        for member in active_members
                        if member["op_type_id"] not in to_capabilities
                    ]
                    if blocked:
                        result_kind = "unchanged"
                        reason: Optional[str] = (
                            f"新供应商「{to_name}」不承接合并段内以下工序，整段未改派：{'、'.join(blocked)}。"
                        )
                    else:
                        result_kind = "update"
                        reason = None
                        targets.append(
                            _MergedGroupTarget(
                                part_no=part_no,
                                group_id=group_id,
                                active_members=active_members,
                            )
                        )
                    rows.append(
                        _preview_row(
                            len(rows) + 1,
                            ref,
                            part,
                            scope_kind="merged_group",
                            sequence=None,
                            start_sequence=group["start_seq"],
                            end_sequence=group["end_seq"],
                            op_type_label=group_labels,
                            kept_days=us_to_days(group["total_us"]),
                            new_supplier_default_days=to_default_days,
                            result=result_kind,
                            reason=reason,
                        )
                    )
                    continue

                if op["source"] != "external" or op["supplier_id"] != from_id:
                    continue
                label = op_type_names[op["op_type_id"]]
                if op["op_type_id"] not in to_capabilities:
                    result_kind = "unchanged"
                    reason = f"新供应商「{to_name}」不承接工种「{label}」，未改派。"
                else:
                    result_kind = "update"
                    reason = None
                    targets.append(_OperationTarget(part_no=part_no, op_id=op["id"]))
                rows.append(
                    _preview_row(
                        len(rows) + 1,
                        ref,
                        part,
                        scope_kind="operation",
                        sequence=op["seq"],
                        start_sequence=None,
                        end_sequence=None,
                        op_type_label=label,
                        kept_days=None if op["ext_us"] is None else us_to_days(op["ext_us"]),
                        new_supplier_default_days=to_default_days,
                        result=result_kind,
                        reason=reason,
                    )
                )

        bound_request = {**request, "state": state}
        return (
            SupplierReassignPreview.build(REASSIGN_OPERATION, bound_request, rows),
            _PreparedReassign(to_id, tuple(targets)),
        )
