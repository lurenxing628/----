"""Supplier changes share captured resource facts and the command transaction."""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional, Set

from core.errors import AppError, ErrorCode
from core.models.supplier import Supplier
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_supplier import normalize_supplier_body, normalize_supplier_input
from core.services.process.workflow_state import invalidate_supplier_confirmations
from data.repositories.supplier_repo import SupplierRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_supplier_state_repo import WorkbenchSupplierStateRepository

from .entities import require_new_resource_code
from .file_input import check_selected_record
from .projection import resource_state_referenced
from .states import ResourceChange


class WorkbenchSupplierService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self._suppliers = SupplierRepository(conn, logger=logger)
        self._identities = WorkbenchIdentityRepository(conn, logger=logger)
        self._query = WorkbenchSupplierStateRepository(conn, logger=logger)

    @staticmethod
    def normalize_input(action: str, payload: Any) -> Dict[str, Any]:
        return normalize_supplier_input(action, payload)

    @staticmethod
    def normalize_import_body(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return normalize_supplier_body(action, payload)

    def prepare(self, action, payload, checked, preparation):
        identity = None if action == "create" else preparation.identity("supplier", checked["identity"]["ref"])
        code = payload["business_code"] if identity is None else identity.entity_key
        if action == "delete":
            if resource_state_referenced("supplier", checked):
                raise WorkbenchCommandRejected("constraint_conflict", "这家供应商还被工序或外协组使用，请先解除这些关联。")
            return ResourceChange(action, code, identity, {}, {})
        if action == "create":
            require_new_resource_code("supplier", code, preparation)
        selected: Optional[Set[str]] = None
        if "relationships" in payload:
            selected = set()
            for ref in payload["relationships"]["op_type_refs"]:
                op_identity = preparation.identity("op_type", ref)
                preparation.selected_record("op_type", op_identity, category="external")
                selected.add(op_identity.entity_key)
        return self._prepare_upsert(action, code, identity, payload, checked, selected_op_types=selected)

    def prepare_import(self, code, identity, payload, checked, *, related):
        action = "create" if identity is None else "update"
        selected: Optional[Set[str]] = None
        if "op_type_codes" in related:
            selected = set()
            for item in related["op_type_codes"]:
                check_selected_record("op_type", item["record"], category="external")
                selected.add(item["identity"]["entity_key"])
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
        return ("active", None) if status == "active" else ("inactive", "pending_review" if status == "pending_review" else "disabled")

    def _invalidate_confirmations_if_updated(self, change) -> None:
        if change.action != "update" or not (change.fields or change.related):
            return
        became_unavailable = change.fields.get("status") == "inactive" or (
            "reason" in change.related and change.related["reason"][0] is not None
        )
        removed_op_types = (
            change.related["op_types"][0] - change.related["op_types"][1]
            if "op_types" in change.related
            else ()
        )
        invalidate_supplier_confirmations(
            self.conn,
            change.business_code,
            became_unavailable=became_unavailable,
            removed_op_types=removed_op_types,
        )

    def apply_prepared(self, change, *, read_identity: bool = True):
        if not self.conn.in_transaction:
            raise RuntimeError("供应商操作必须在外层工作台命令事务中执行。")
        code, identity = change.business_code, change.identity
        if change.action == "delete":
            self._delete(code)
        elif change.action == "create":
            self._suppliers.create(Supplier(supplier_id=code, **change.fields))
            if read_identity:
                identity = self._identities.find_active("supplier", code)
        elif change.fields:
            self._suppliers.update(code, change.fields)
        if "op_types" in change.related:
            self._query.replace_op_types(code, *change.related["op_types"])
        if "reason" in change.related:
            reason, exists = change.related["reason"]
            self._query.write_reason(code, reason, exists=exists)
        self._invalidate_confirmations_if_updated(change)
        changed = change.action != "update" or bool(change.fields or change.related)
        return WorkbenchCommandOutcome(
            "committed" if changed else "unchanged",
            {"entity_ref": None if identity is None else identity.ref, "business_code": code},
        )

    def _delete(self, code):
        try:
            self._suppliers.delete(code)
        except AppError as exc:
            if (exc.code == ErrorCode.DB_INTEGRITY_ERROR and isinstance(exc.cause, sqlite3.IntegrityError)
                    and str(exc.cause) == "FOREIGN KEY constraint failed"):
                raise WorkbenchCommandRejected("constraint_conflict", "这家供应商还被其他资料使用，请先解除这些关联。") from exc
            raise
