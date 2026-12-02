"""SELECT-only outsourcing catalog and original-instance history.

Judgement over WorkbenchOutsourcingRepository facts (missing schema, unknown
receipt, row caps) lives here; the repository only reads.
"""

from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple, TypedDict, cast

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_outsourcing import (
    MAX_ROWS,
    page_meta,
    pagination,
    reference,
    reject,
)
from core.services.workbench.facts.source_revisions import (
    OUTSOURCING_SOURCE_KEYS,
    read_source_revisions,
)
from data.repositories.workbench_outsourcing_repo import WorkbenchOutsourcingRepository

from .projection import fact, receipt
from .source import (
    RegisteredTarget,
    WorkbenchOutsourcingSourceService,
    project_target_row,
    project_target_rows,
)


class CapturedReceiptFacts(TypedDict):
    header: Dict[str, Any]
    latest: Dict[str, Any]


class WorkbenchOutsourcingService:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchOutsourcingRepository(conn)
        self.sources = WorkbenchOutsourcingSourceService(conn)

    # ---- judgement over repository facts ----

    def admitted_receipt(self, ref) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        raw = self.repo.receipt_facts([ref])[ref]
        header = self.header_from_row(raw["header"])
        return header, cast(Dict[str, Any], raw["latest"])

    @staticmethod
    def header_from_row(header: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Admit a receipt header without reading its members again."""
        if header is None:
            reject("外协原登记不存在，未改读其他对象。", "entity_not_found", 404)
        return header

    # ---- snapshots and projections ----

    @contextmanager
    def read_snapshot(self):
        with TransactionManager(self.conn).transaction():
            yield

    def _bind_revisions(self, bind_snapshot) -> None:
        """Bind the read to the outsourcing source revisions, once, before anything else loads: a continuation's
        changed sources reject it here, ahead of a missing receipt or batch. Every public read enters here before
        its first query, so this is where the caller-owned snapshot is required."""
        if not self.conn.in_transaction:
            raise RuntimeError("Outsourcing reads require a caller-owned snapshot")
        bind_snapshot({"revisions": read_source_revisions(self.conn, OUTSOURCING_SOURCE_KEYS)})

    def capture_receipts(self) -> Dict[str, CapturedReceiptFacts]:
        count, captured = self.repo.all_receipt_facts(MAX_ROWS)
        if count > MAX_ROWS:
            reject(f"外协登记超过{MAX_ROWS}项，请限定批次。", "query_too_large", 413)
        return cast(Dict[str, CapturedReceiptFacts], captured)

    @staticmethod
    def _receipt_item(header, latest, now, *, state: str, issues: list) -> Dict[str, Any]:
        result = receipt(header, latest, now, source_state=state, issues=issues)
        result["can_preview"] = state == "current"
        return result

    def receipt_from_facts(
        self, header, latest, now, *, sources
    ) -> Tuple[Dict[str, Any], Optional[RegisteredTarget]]:
        """Project a receipt DTO after validating its registered target in the caller's snapshot, with the validated
        target for a caller that signs it; a receipt whose source is unavailable has none."""
        try:
            registered = sources.registered_target(header["target"])
        except WorkbenchCommandRejected as exc:
            if exc.code not in ("entity_not_found", "constraint_conflict"):
                raise
            issues = [{"code": exc.code, "message": str(exc)}]
            return self._receipt_item(header, latest, now, state="source_unavailable", issues=issues), None
        return self._receipt_item(header, latest, now, state="current", issues=[]), registered

    def _read_detail(self, ref, *, as_of, bind_snapshot):
        reference(ref)
        self._bind_revisions(bind_snapshot)
        header, latest = self.admitted_receipt(ref)
        item, _ = self.receipt_from_facts(
            header,
            latest,
            as_of,
            sources=self.sources.capture([header["target"]]),
        )
        return item, latest["sequence"]

    def detail(self, ref, *, as_of, bind_snapshot):
        item, _total = self._read_detail(ref, as_of=as_of, bind_snapshot=bind_snapshot)
        return {"item": item}

    def history(self, ref, *, number=1, size=20, as_of, bind_snapshot):
        pagination(number, size)
        item, total = self._read_detail(ref, as_of=as_of, bind_snapshot=bind_snapshot)
        rows, paging = self.repo.history(ref, number, size, total=total)
        return {"item": item, "history": {"items": [fact(row) for row in rows], "page": paging}}

    def receipts(self, *, batch_ref=None, status="all", number=1, size=20, as_of, bind_snapshot):
        if batch_ref is not None:
            reference(batch_ref)
        if status not in ("all", "awaiting", "overdue", "returned"):
            reject("外协筛选状态无效。", status=400)
        pagination(number, size)
        as_of_text = as_of.isoformat(timespec="seconds")
        self._bind_revisions(bind_snapshot)
        raw_items, total = self.repo.receipt_page(
            batch_ref=batch_ref,
            status=status,
            as_of_text=as_of_text,
            number=number,
            size=size,
        )
        if raw_items:
            sources = self.sources.capture([header["target"] for header, _ in raw_items])
            rows = [
                self.receipt_from_facts(header, latest, as_of, sources=sources)[0]
                for header, latest in raw_items
            ]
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
        bind_snapshot,
        check_operation_refs=None,
    ):
        if batch_ref is not None:
            reference(batch_ref)
        if type(query) is not str or len(query) > 200 or "\x00" in query:
            reject("查找内容须为不超过 200 字的文字。", status=400)
        query = query.strip()
        pagination(number, size)
        self._bind_revisions(bind_snapshot)
        page_rows, total = self.sources.target_page(
            batch_ref, query, number=number, size=size
        )
        rows = project_target_rows(page_rows)
        page_refs = {row["operation_ref"] for row in page_rows}
        missing_check_refs = [ref for ref in check_operation_refs if ref not in page_refs] if check_operation_refs else []
        extra_checked_by_ref = (
            self.sources.repo.target_rows_by_operation_refs(missing_check_refs)
            if missing_check_refs
            else {}
        )
        extra_items = [
            project_target_row(row)
            for row in extra_checked_by_ref.values()
            if row["source"] == "external"
        ]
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
                    checked.append({
                        "operation_ref": op_ref,
                        "status": status,
                        "item": item,
                        "outsourcing_ref": item["outsourcing_ref"],
                    })
                    continue
                raw_row = extra_checked_by_ref.get(op_ref)
                if raw_row is None:
                    checked.append({
                        "operation_ref": op_ref,
                        "status": "missing",
                        "item": None,
                        "outsourcing_ref": None,
                    })
                else:
                    checked.append({
                        "operation_ref": op_ref,
                        "status": "not_external",
                        "item": None,
                        "outsourcing_ref": raw_row["outsourcing_ref"],
                    })
            result["checked_operations"] = checked
        return result
