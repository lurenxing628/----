"""Supplier changes share captured resource facts and the command transaction."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import AbstractSet, Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, cast

from core.errors import AppError, ErrorCode
from core.models.supplier import Supplier
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import reject_action_row
from core.models.workbench_supplier import normalize_supplier_body, normalize_supplier_input
from core.services.process.workflow_settlement import settle_part_workflows
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.supplier_repo import SupplierRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_supplier_state_repo import WorkbenchSupplierStateRepository

from .entities import require_new_resource_code
from .file_input import admit_imported_relation
from .projection import referenced_delete_message, resource_action_policy, resource_state_referenced
from .states import ResourceChange

LAST_AVAILABLE_SUPPLIER_MESSAGE = "全厂至少要保留一家可用供应商，不能停用或删除最后一家可用供应商。"
_DELETE_ACTION = "supplier.delete"


def _leaves_available(change: ResourceChange) -> bool:
    return change.action == "delete" or (change.action == "update" and change.fields.get("status") == "inactive")


def final_available_supplier_ids(
    available_ids: AbstractSet[str],
    changes: Iterable[ResourceChange],
) -> Set[str]:
    """计算整条命令执行后的可用供应商集合（启用且无停用原因）。"""
    final = set(available_ids)
    for change in changes:
        code = change.business_code
        if change.action == "delete":
            final.discard(code)
        elif change.action == "create":
            if change.fields["status"] == "active":
                final.add(code)
        elif "status" in change.fields:
            if change.fields["status"] == "active":
                final.add(code)
            else:
                final.discard(code)
    return final


def exhausts_available_suppliers(available_ids: AbstractSet[str], changes: Iterable[ResourceChange]) -> bool:
    """整条命令执行前全厂还有可用供应商、执行后一家都没有了。命令准备、写锁内确认、批量删除与文件的整批预检，
    以及列表、详情的删除能力都按这一个终态判断。"""
    return bool(available_ids) and not final_available_supplier_ids(available_ids, changes)


def _delete_change(identity) -> ResourceChange:
    return ResourceChange("delete", identity.entity_key, identity, {}, {})


class WorkbenchSupplierService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.logger = logger
        self._suppliers = SupplierRepository(conn, logger=logger)
        self._identities = WorkbenchIdentityRepository(conn, logger=logger)
        self._query = WorkbenchSupplierStateRepository(conn, logger=logger)

    @staticmethod
    def normalize_input(action: str, payload: Any) -> Dict[str, Any]:
        return normalize_supplier_input(action, payload)

    @staticmethod
    def normalize_import_body(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return normalize_supplier_body(action, payload)

    def prepare_delete(self, checked, preparation) -> ResourceChange:
        identity = preparation.identity("supplier", checked["identity"]["ref"])
        if resource_state_referenced("supplier", checked):
            raise WorkbenchCommandRejected("constraint_conflict", referenced_delete_message("supplier"))
        return _delete_change(identity)

    def action_policies(self, records) -> List[Tuple[List[str], Dict[str, bool], List[Dict[str, str]]]]:
        """列表或详情里每家供应商的操作能力（``resource_action_policy`` 同形）。删除除了看引用，还按删除命令的终态
        判断：删掉它全厂就没有可用供应商时不能删，原因与命令拒绝同一句。全厂可用供应商集合在调用方的读快照里只读一次、
        整页共用；没有一家能按引用删除时不读。"""
        policies = [resource_action_policy("supplier", record.state) for record in records]
        if not any(capabilities[_DELETE_ACTION] for _actions, capabilities, _blocked in policies):
            return policies
        available = self._query.active_available_supplier_ids()
        for record, (actions, capabilities, blocked) in zip(records, policies):
            if capabilities[_DELETE_ACTION] and exhausts_available_suppliers(
                available, [_delete_change(record.identity)]
            ):
                actions.remove(_DELETE_ACTION)
                capabilities[_DELETE_ACTION] = False
                blocked.append(
                    {
                        "action": _DELETE_ACTION,
                        "code": "constraint_conflict",
                        "message": LAST_AVAILABLE_SUPPLIER_MESSAGE,
                    }
                )
        return policies

    def _exhausting_available_ids(self, changes: Sequence[ResourceChange]) -> Optional[Set[str]]:
        if not any(_leaves_available(change) for change in changes):
            return None
        available = self._query.active_available_supplier_ids()
        return available if exhausts_available_suppliers(available, changes) else None

    def require_available_suppliers_remain(self, changes: Sequence[ResourceChange]) -> None:
        if self._exhausting_available_ids(changes) is not None:
            raise WorkbenchCommandRejected("constraint_conflict", LAST_AVAILABLE_SUPPLIER_MESSAGE)

    def reject_if_exhausts_available(
        self,
        planned: Sequence[Tuple[Dict[str, Any], Optional[ResourceChange]]],
        *,
        field: str,
    ) -> None:
        # 只有被拒行没有变更：没被拒的每一行都带着它的变更。
        valid = [(row, cast(ResourceChange, change)) for row, change in planned if row["result"] != "rejected"]
        available = self._exhausting_available_ids([change for _row, change in valid])
        if available is None:
            return
        for row, change in valid:
            if change.business_code in available and _leaves_available(change):
                reject_action_row(row, LAST_AVAILABLE_SUPPLIER_MESSAGE, code="constraint_conflict", field=field)

    def prepare(self, action, payload, checked, preparation):
        if action == "delete":
            change = self.prepare_delete(checked, preparation)
            self.require_available_suppliers_remain([change])
            return change
        identity = None if action == "create" else preparation.identity("supplier", checked["identity"]["ref"])
        code = payload["business_code"] if identity is None else identity.entity_key
        if action == "create":
            require_new_resource_code("supplier", code, preparation)
        selected: Optional[Set[str]] = None
        if "relationships" in payload:
            selected = set()
            for ref in payload["relationships"]["op_type_refs"]:
                op_identity = preparation.identity("op_type", ref)
                preparation.selected_record("op_type", op_identity, category="external")
                selected.add(op_identity.entity_key)
        change = self._prepare_upsert(action, code, identity, payload, checked, selected_op_types=selected)
        self.require_available_suppliers_remain([change])
        return change

    def prepare_import(self, code, identity, payload, checked, *, related):
        action = "create" if identity is None else "update"
        selected: Optional[Set[str]] = None
        if "op_type_codes" in related:
            selected = {
                admit_imported_relation("op_type", item, field="op_type_codes", category="external")
                for item in related["op_type_codes"]
            }
        return self._prepare_upsert(action, code, identity, payload, checked, selected_op_types=selected)

    def _prepare_upsert(self, action, code, identity, payload, checked, *, selected_op_types: Optional[Set[str]]):
        """``checked`` is the stored supplier's write state; a new supplier (``create``) has none.
        ``selected_op_types`` 是这次提交的完整外协工种：``None`` 表示没提交、保持不变，空集表示清空。"""
        fields = dict(payload["fields"])
        if "label" in payload:
            fields["name"] = payload["label"]
        related = {}
        if action == "create":
            # 新建没有已存状态：状态缺省为启用，停用原因与外协工种都是从无到有。
            status, reason = self._stored_status(fields.pop("status", "active"))
            fields["status"] = status
            if reason is not None:
                related["reason"] = reason, False
            if selected_op_types:
                related["op_types"] = set(), selected_op_types
            return ResourceChange(action, code, identity, fields, related)
        supplier = checked["supplier"]
        profile = supplier["profile"]
        if "status" in fields:
            status, reason = self._stored_status(fields.pop("status"))
            fields["status"] = status
            stored_reason = profile["inactive_reason"] if profile else None
            effective_reason = stored_reason if status == supplier["status"] else None
            if reason != effective_reason:
                related["reason"] = reason, profile is not None
        if selected_op_types is not None:
            existing = {item["identity"]["entity_key"] for item in supplier["op_types"]}
            if existing != selected_op_types:
                related["op_types"] = existing, selected_op_types
        changes = {key: value for key, value in fields.items() if supplier[key] != value}
        return ResourceChange(action, code, identity, changes, related)

    @staticmethod
    def _stored_status(status):
        return (
            ("active", None)
            if status == "active"
            else ("inactive", "pending_review" if status == "pending_review" else "disabled")
        )

    @staticmethod
    def _affects_process_workflow(change: ResourceChange) -> bool:
        return change.action == "update" and (
            "status" in change.fields or "reason" in change.related or "op_types" in change.related
        )

    def apply_prepared_many(self, changes: Sequence[ResourceChange], *, now: datetime) -> List[WorkbenchCommandOutcome]:
        """在外层命令事务里写入整批供应商变更；状态、停用原因或承接工种有变时，对挂这些供应商的零件用 ``now``
        结算一次工艺确认章（改名、备注、默认周期不影响工艺资料是否齐全，不结算）。"""
        if not self.conn.in_transaction:
            raise RuntimeError("供应商操作必须在外层工作台命令事务中执行。")
        created_codes: List[str] = []
        affected_suppliers: List[str] = []
        for change in changes:
            code = change.business_code
            if change.action == "delete":
                self._delete(code)
            elif change.action == "create":
                self._suppliers.create(Supplier(supplier_id=code, **change.fields))
                created_codes.append(code)
            elif change.fields:
                self._suppliers.update(code, change.fields)
            if "op_types" in change.related:
                self._query.replace_op_types(code, *change.related["op_types"])
            if "reason" in change.related:
                reason, exists = change.related["reason"]
                self._query.write_reason(code, reason, exists=exists)
            if self._affects_process_workflow(change):
                affected_suppliers.append(code)
        if affected_suppliers:
            part_nos = PartOperationRepository(self.conn, logger=self.logger).part_nos_using_suppliers(
                affected_suppliers
            )
            settle_part_workflows(self.conn, part_nos, now=now)
        identities = self._identities.active_map("supplier", created_codes) if created_codes else {}
        outcomes: List[WorkbenchCommandOutcome] = []
        for change in changes:
            code = change.business_code
            # 新增在写入后才有身份，取刚生成的；更新和删除用准备时已准入的身份。
            identity = identities[code] if change.identity is None else change.identity
            changed = change.action != "update" or bool(change.fields or change.related)
            outcomes.append(
                WorkbenchCommandOutcome(
                    "committed" if changed else "unchanged",
                    {"entity_ref": identity.ref, "business_code": code},
                )
            )
        return outcomes

    def apply_prepared(self, change: ResourceChange, *, now: datetime) -> WorkbenchCommandOutcome:
        return self.apply_prepared_many([change], now=now)[0]

    def _delete(self, code):
        try:
            self._suppliers.delete(code)
        except AppError as exc:
            if (
                exc.code == ErrorCode.DB_INTEGRITY_ERROR
                and isinstance(exc.cause, sqlite3.IntegrityError)
                and str(exc.cause) == "FOREIGN KEY constraint failed"
            ):
                raise WorkbenchCommandRejected(
                    "constraint_conflict", "这家供应商还被其他资料使用，请先解除这些关联。"
                ) from exc
            raise
