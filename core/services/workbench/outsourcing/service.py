"""SELECT-only outsourcing catalog and original-instance history.

Judgement over WorkbenchOutsourcingRepository facts (missing schema, unknown
receipt, row caps) lives here; the repository only reads.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Tuple, cast

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_outsourcing import (
    page_meta,
    pagination,
    reference,
    reject,
)
from data.repositories.workbench_outsourcing_repo import WorkbenchOutsourcingRepository

from .projection import fact, receipt
from .source import (
    RegisteredTarget,
    WorkbenchOutsourcingSourceService,
    project_target_rows,
    resolve_target_external_cycles,
)


@dataclass(frozen=True)
class VerifiedReceipt:
    """Time-independent verified receipt facts shared by outsourcing catalog/detail and dashboard L1/L2."""

    header: Dict[str, Any]
    latest: Dict[str, Any]
    registered: Optional[RegisteredTarget]
    issues: Tuple[Dict[str, Any], ...]

    @property
    def target_quantity(self) -> Optional[int]:
        return None if self.registered is None else self.registered.target_quantity

    @property
    def source_state(self) -> str:
        return "current" if self.registered is not None else "source_unavailable"

    def project(self, now: datetime) -> Dict[str, Any]:
        result = receipt(
            self.header,
            self.latest,
            now,
            target_quantity=self.target_quantity,
            source_state=self.source_state,
            issues=list(self.issues),
        )
        result["can_preview"] = self.registered is not None
        return result


def verify_receipt(sources, header: Dict[str, Any], latest: Dict[str, Any]) -> VerifiedReceipt:
    """Verify a receipt's registered target once in the caller's snapshot without baking ``now``."""
    try:
        registered = sources.registered_target(header["target"])
    except WorkbenchCommandRejected as exc:
        if exc.code not in ("entity_not_found", "constraint_conflict"):
            raise
        return VerifiedReceipt(
            header=header,
            latest=latest,
            registered=None,
            issues=({"code": exc.code, "message": str(exc)},),
        )
    return VerifiedReceipt(
        header=header,
        latest=latest,
        registered=registered,
        issues=(),
    )


class WorkbenchOutsourcingService:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchOutsourcingRepository(conn)
        self.sources = WorkbenchOutsourcingSourceService(conn)

    # ---- judgement over repository facts ----

    def admitted_receipt(self, ref) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        raw = self.repo.receipt_facts([ref])[ref]
        header = raw["header"]
        if header is None:
            reject("找不到这条外协登记，请刷新后重新选择。", "entity_not_found", 404)
        return header, cast(Dict[str, Any], raw["latest"])

    # ---- snapshots and projections ----

    @contextmanager
    def read_snapshot(self):
        with TransactionManager(self.conn).transaction():
            yield

    def _require_snapshot(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("Outsourcing reads require a caller-owned snapshot")

    def _read_detail(self, ref, *, as_of):
        """One receipt with each member's reported quantity in the execution ledger, next to the pieces returned."""
        reference(ref)
        self._require_snapshot()
        header, latest = self.admitted_receipt(ref)
        item = verify_receipt(self.sources.capture([header["target"]]), header, latest).project(as_of)
        item["reported_quantities"] = self.repo.reported_quantities(header["target"]["operation_refs"])
        return item, latest

    def detail(self, ref, *, as_of):
        item, _latest = self._read_detail(ref, as_of=as_of)
        return {"item": item}

    def history(self, ref, *, number=1, size=20, as_of):
        pagination(number, size)
        item, latest = self._read_detail(ref, as_of=as_of)
        rows, paging = self.repo.history(ref, number, size, total=latest["sequence"])
        return {"item": item, "history": {"items": [fact(row, latest) for row in rows], "page": paging}}

    @staticmethod
    def _validate_query(query: Any) -> str:
        if type(query) is not str or len(query) > 200 or "\x00" in query:
            reject("查找内容须为不超过 200 字的文字。", status=400)
        return query.strip()

    def receipts(self, *, batch_ref=None, status="all", query="", number=1, size=20, as_of):
        if batch_ref is not None:
            reference(batch_ref)
        if status not in ("all", "awaiting", "overdue", "returned"):
            reject("外协筛选状态无效。", status=400)
        query = self._validate_query(query)
        pagination(number, size)
        as_of_text = as_of.isoformat(timespec="seconds")
        self._require_snapshot()
        raw_items, total = self.repo.receipt_page(
            batch_ref=batch_ref,
            status=status,
            as_of_text=as_of_text,
            number=number,
            size=size,
            query=query,
        )
        if raw_items:
            sources = self.sources.capture([header["target"] for header, _ in raw_items])
            rows = [verify_receipt(sources, header, latest).project(as_of) for header, latest in raw_items]
        else:
            rows = []
        return {
            "items": rows,
            "page": page_meta(number, size, total),
            "as_of": as_of_text,
            "tracking_basis": "manual_receipt_facts",
        }

    def targets(
        self,
        *,
        batch_ref=None,
        query="",
        number=1,
        size=20,
        check_operation_refs=None,
    ):
        if batch_ref is not None:
            reference(batch_ref)
        query = self._validate_query(query)
        pagination(number, size)
        self._require_snapshot()
        page_rows, total = self.sources.target_page(batch_ref, query, number=number, size=size)
        page_refs = {row["operation_ref"] for row in page_rows}
        missing_check_refs = (
            [ref for ref in check_operation_refs if ref not in page_refs] if check_operation_refs else []
        )
        extra_checked_by_ref = (
            self.sources.repo.target_rows_by_operation_refs(missing_check_refs) if missing_check_refs else {}
        )
        extra_external_rows = [row for row in extra_checked_by_ref.values() if row["source"] == "external"]
        all_external_rows = [*page_rows, *extra_external_rows] if extra_external_rows else page_rows
        contexts_by_op_id, merged_member_ops = self.sources.repo.external_contexts_for_operations(all_external_rows)
        cycles_by_ref = resolve_target_external_cycles(all_external_rows, contexts_by_op_id, merged_member_ops)
        rows = project_target_rows(page_rows, cycles_by_ref)
        extra_items = project_target_rows(extra_external_rows, cycles_by_ref)
        result: Dict[str, Any] = {
            "items": rows,
            "page": page_meta(number, size, total),
            "grouping_basis": "explicit_receipt_membership",
            "dates_inferred": False,
        }
        if check_operation_refs is not None:
            projected_by_ref = {item["operation_ref"]: item for item in rows + extra_items}
            checked = []
            for op_ref in check_operation_refs:
                item = projected_by_ref.get(op_ref)
                if item is not None:
                    status = (
                        "registered"
                        if item["outsourcing_ref"] is not None
                        else ("eligible" if item["can_register"] else "ineligible")
                    )
                    checked.append(
                        {
                            "operation_ref": op_ref,
                            "status": status,
                            "item": item,
                            "outsourcing_ref": item["outsourcing_ref"],
                        }
                    )
                    continue
                raw_row = extra_checked_by_ref.get(op_ref)
                if raw_row is None:
                    checked.append(
                        {
                            "operation_ref": op_ref,
                            "status": "missing",
                            "item": None,
                            "outsourcing_ref": None,
                        }
                    )
                else:
                    checked.append(
                        {
                            "operation_ref": op_ref,
                            "status": "not_external",
                            "item": None,
                            "outsourcing_ref": raw_row["outsourcing_ref"],
                        }
                    )
            result["checked_operations"] = checked
        return result
