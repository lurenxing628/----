"""Shipment membership, inline receipt status and append-only confirmation history.

Each fact row records one registration and the pieces that arrived with it; the receipt row keeps the latest record,
including the pieces counted back so far and the latest arrival.

Judgement (missing schema, unknown receipt, member drift, row caps) belongs to
core.services.workbench.outsourcing.service; this module only returns what is stored.
"""

import json
from typing import Any, Dict, List, Optional, TypedDict

from core.infrastructure.workbench_outsourcing_schema import RETURNED_PREDICATE, UNRETURNED_PREDICATE
from core.models.content import read_stored_json
from core.models.workbench_outsourcing import document_text, page_meta
from core.shared.refs import new_ref


class RawReceiptFacts(TypedDict):
    header: Optional[Dict[str, Any]]
    latest: Optional[Dict[str, Any]]


_RECEIPT_READ_COLUMNS = (
    "outsourcing_ref,target_kind,batch_ref,supplier_ref,origin_json,created_at,"
    "latest_fact_ref,history_count,sent,planned,returned,returned_quantity,last_arrival_at,"
    "confirmed_state,declared_operator,local_operator,reason,recorded_at"
)

# 主列表搜索唯一谓词：命中封存 origin_json（成员工序已随登记封存且受登记结构保护，多成员合并单以单个
# EXISTS 检索绝不因 JOIN 产生重复行）；COUNT(*) 与分页 SELECT 共用同一 WHERE 谓词。
_RECEIPT_SEARCH_PREDICATE = (
    "("
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.batch.business_code'), '')), ?)>0 OR "
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.batch.label'), '')), ?)>0 OR "
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.part.business_code'), '')), ?)>0 OR "
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.part.label'), '')), ?)>0 OR "
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.supplier.business_code'), '')), ?)>0 OR "
    "instr(aps_casefold(COALESCE(json_extract(WorkbenchOutsourcingReceipts.origin_json, '$.supplier.label'), '')), ?)>0 OR "
    "instr(aps_casefold(WorkbenchOutsourcingReceipts.declared_operator), ?)>0 OR "
    "EXISTS ("
    "SELECT 1 FROM json_each(WorkbenchOutsourcingReceipts.origin_json, '$.operations') op "
    "WHERE instr(aps_casefold(COALESCE(json_extract(op.value, '$.business_code'), '')), ?)>0 "
    "OR instr(aps_casefold(COALESCE(json_extract(op.value, '$.label'), '')), ?)>0"
    ")"
    ")"
)
_RECEIPT_SEARCH_PARAM_COUNT = _RECEIPT_SEARCH_PREDICATE.count("?")


class WorkbenchOutsourcingRepository:
    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def _header(row, members: List[str]) -> Dict[str, Any]:
        origin = read_stored_json(row["origin_json"], dict)
        return {
            "outsourcing_ref": row["outsourcing_ref"],
            "target_kind": row["target_kind"],
            "batch_ref": row["batch_ref"],
            "supplier_ref": row["supplier_ref"],
            "created_at": row["created_at"],
            "origin": origin,
            "target": {
                "kind": row["target_kind"],
                "batch_ref": row["batch_ref"],
                "supplier_ref": row["supplier_ref"],
                "operation_refs": members,
            },
        }

    @staticmethod
    def _latest(row) -> Dict[str, Any]:
        return {
            "fact_ref": row["latest_fact_ref"],
            "outsourcing_ref": row["outsourcing_ref"],
            "sequence": row["history_count"],
            "sent": row["sent"],
            "planned": row["planned"],
            "returned": row["returned"],
            "returned_quantity": row["returned_quantity"],
            "last_arrival_at": row["last_arrival_at"],
            "confirmed_state": row["confirmed_state"],
            "declared_operator": row["declared_operator"],
            "local_operator": row["local_operator"],
            "reason": row["reason"],
            "recorded_at": row["recorded_at"],
        }

    def _members(self, refs: List[str]) -> Dict[str, List[str]]:
        members: Dict[str, List[str]] = {ref: [] for ref in refs}
        for row in self.conn.execute(
            "SELECT outsourcing_ref, operation_ref FROM WorkbenchOutsourcingMembers "
            "WHERE outsourcing_ref IN (SELECT value FROM json_each(?)) ORDER BY operation_ref",
            (json.dumps(refs),),
        ):
            members[row["outsourcing_ref"]].append(row["operation_ref"])
        return members

    def receipt_facts(self, refs) -> Dict[str, RawReceiptFacts]:
        """Read headers, sorted members and inline latest status for these receipt refs once."""
        captured: Dict[str, RawReceiptFacts] = {ref: {"header": None, "latest": None} for ref in refs}
        rows = {
            row["outsourcing_ref"]: row
            for row in self.conn.execute(
                "SELECT " + _RECEIPT_READ_COLUMNS + " FROM WorkbenchOutsourcingReceipts "
                "WHERE outsourcing_ref IN (SELECT value FROM json_each(?))",
                (json.dumps(list(captured)),),
            )
        }
        if not rows:
            return captured
        members = self._members(list(rows))
        for ref, row in rows.items():
            captured[ref] = {
                "header": self._header(row, members[ref]),
                "latest": self._latest(row),
            }
        return captured

    def iter_receipt_chunks(self, *, chunk_size: int = 500):
        """Stream all receipt rows with members in primary-key order without a global row cap."""
        last_ref: Optional[str] = None
        while True:
            if last_ref is None:
                rows = self.conn.execute(
                    "SELECT "
                    + _RECEIPT_READ_COLUMNS
                    + " FROM WorkbenchOutsourcingReceipts ORDER BY outsourcing_ref LIMIT ?",
                    (chunk_size,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT "
                    + _RECEIPT_READ_COLUMNS
                    + " FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref > ? ORDER BY outsourcing_ref LIMIT ?",
                    (last_ref, chunk_size),
                ).fetchall()
            if not rows:
                break
            last_ref = rows[-1]["outsourcing_ref"]
            members = self._members([row["outsourcing_ref"] for row in rows])
            yield [
                (
                    row["outsourcing_ref"],
                    self._header(row, members[row["outsourcing_ref"]]),
                    self._latest(row),
                )
                for row in rows
            ]

    def receipt_page(
        self,
        *,
        batch_ref: Optional[str],
        status: str,
        as_of_text: str,
        number: int,
        size: int,
        query: str = "",
    ):
        """Filter and slice WorkbenchOutsourcingReceipts via B-Tree indexes before reading members."""
        clauses: List[str] = []
        params: List[Any] = []
        if batch_ref is not None:
            clauses.append("batch_ref=?")
            params.append(batch_ref)
        # 待回与逾期都是“还没整单回厂”，已回厂是“整单回厂”：与两条部分索引同一谓词。
        if status == "awaiting":
            clauses.append(UNRETURNED_PREDICATE)
        elif status == "overdue":
            clauses.append(UNRETURNED_PREDICATE + " AND planned<?")
            params.append(as_of_text)
        elif status == "returned":
            clauses.append(RETURNED_PREDICATE)
        if query:
            clauses.append(_RECEIPT_SEARCH_PREDICATE)
            params.extend([query.casefold()] * _RECEIPT_SEARCH_PARAM_COUNT)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = self.conn.execute(
            "SELECT COUNT(*) FROM WorkbenchOutsourcingReceipts" + where,
            params,
        ).fetchone()[0]
        offset = (number - 1) * size
        if total == 0 or offset >= total:
            return [], total
        rows = self.conn.execute(
            "SELECT "
            + _RECEIPT_READ_COLUMNS
            + " FROM WorkbenchOutsourcingReceipts"
            + where
            + " ORDER BY outsourcing_ref LIMIT ? OFFSET ?",
            [*params, size, offset],
        ).fetchall()
        members = self._members([row["outsourcing_ref"] for row in rows])
        items = [
            (
                self._header(row, members[row["outsourcing_ref"]]),
                self._latest(row),
            )
            for row in rows
        ]
        return items, total

    def history(self, ref, number: int, size: int, *, total: int):
        """One page of facts, newest first. ``next_before_json`` is the next fact's stored before-record, which is
        this fact's after-record; the newest fact has none (its after-record is the receipt row)."""
        offset = (number - 1) * size
        if offset >= total:
            return [], page_meta(number, size, total)
        rows = self.conn.execute(
            "SELECT f.*, n.before_json AS next_before_json FROM WorkbenchOutsourcingFacts f "
            "LEFT JOIN WorkbenchOutsourcingFacts n ON n.previous_fact_ref=f.fact_ref "
            "WHERE f.outsourcing_ref=? ORDER BY f.sequence DESC LIMIT ? OFFSET ?",
            (ref, size, offset),
        ).fetchall()
        return [dict(row) for row in rows], page_meta(number, size, total)

    def earliest_arrival_at(self, ref: str) -> Optional[str]:
        """Earliest arrival timestamp after the latest zero-quantity state on this receipt, or None."""
        return self.conn.execute(
            """SELECT MIN(COALESCE(json_extract(before_json, '$.last_arrival_at'), arrival_at))
               FROM WorkbenchOutsourcingFacts
               WHERE outsourcing_ref = ?
                 AND arrival_at IS NOT NULL
                 AND sequence > COALESCE(
                     (SELECT MAX(sequence)
                      FROM WorkbenchOutsourcingFacts
                      WHERE outsourcing_ref = ?
                        AND confirmed_state IN ('in_transit', 'awaiting_confirmation')),
                     0
                 )""",
            (ref, ref),
        ).fetchone()[0]

    def reported_quantities(self, operation_refs: List[str]) -> Dict[str, Dict[str, int]]:
        """Execution ledger report counts and known completed quantity for each operation."""
        return {
            row["operation_ref"]: {
                "active_report_count": row["active_report_count"],
                "known_completed_quantity": row["known_completed_quantity"],
                "unknown_quantity_count": row["unknown_quantity_count"],
            }
            for row in self.conn.execute(
                "SELECT j.value AS operation_ref, "
                "COALESCE(s.active_report_count, 0) AS active_report_count, "
                "COALESCE(s.known_completed_quantity, 0) AS known_completed_quantity, "
                "COALESCE(s.unknown_quantity_count, 0) AS unknown_quantity_count "
                "FROM json_each(?) j LEFT JOIN OperationExecutionStates s ON s.operation_ref=j.value",
                (json.dumps(operation_refs),),
            )
        }

    def append(self, prepared, *, request_key, local_operator, now):
        if not self.conn.in_transaction:
            raise RuntimeError("Outsourcing persistence requires the command transaction")
        previous = prepared["previous"]
        ref = prepared["ref"] or new_ref()
        fact_ref = new_ref()
        target, source = prepared["target"], prepared["source"]
        record = prepared["record"]
        values = record.values
        declared_operator = prepared["input"]["declared_operator"]
        reason = record.reason
        sequence = previous["sequence"] + 1 if previous else 1
        before_text = document_text(prepared["before"])
        if previous is None:
            origin_text = document_text(source["public"])
            identity_text = document_text(source["identity"])
            self.conn.execute(
                """INSERT INTO WorkbenchOutsourcingReceipts(
                    outsourcing_ref,target_kind,batch_ref,supplier_ref,
                    origin_json,identity_json,created_at,
                    latest_fact_ref,history_count,sent,planned,returned,returned_quantity,last_arrival_at,
                    confirmed_state,declared_operator,local_operator,reason,recorded_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ref,
                    target["kind"],
                    target["batch_ref"],
                    target["supplier_ref"],
                    origin_text,
                    identity_text,
                    now,
                    fact_ref,
                    1,
                    values["sent"],
                    values["planned"],
                    values["returned"],
                    values["returned_quantity"],
                    values["last_arrival_at"],
                    values["confirmedState"],
                    declared_operator,
                    local_operator,
                    reason,
                    now,
                ),
            )
            self.conn.executemany(
                "INSERT INTO WorkbenchOutsourcingMembers(operation_ref,outsourcing_ref) VALUES (?,?)",
                [(op, ref) for op in target["operation_refs"]],
            )
        else:
            self.conn.execute(
                """UPDATE WorkbenchOutsourcingReceipts SET
                    latest_fact_ref=?,history_count=?,sent=?,planned=?,returned=?,returned_quantity=?,
                    last_arrival_at=?,confirmed_state=?,declared_operator=?,local_operator=?,reason=?,recorded_at=?
                WHERE outsourcing_ref=?""",
                (
                    fact_ref,
                    sequence,
                    values["sent"],
                    values["planned"],
                    values["returned"],
                    values["returned_quantity"],
                    values["last_arrival_at"],
                    values["confirmedState"],
                    declared_operator,
                    local_operator,
                    reason,
                    now,
                    ref,
                ),
            )
        self.conn.execute(
            """INSERT INTO WorkbenchOutsourcingFacts(
                fact_ref,outsourcing_ref,sequence,previous_fact_ref,
                sent,planned,returned,confirmed_state,arrival_at,arrival_quantity,
                declared_operator,local_operator,reason,recorded_at,
                before_json,request_key
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fact_ref,
                ref,
                sequence,
                previous["fact_ref"] if previous else None,
                values["sent"],
                values["planned"],
                values["returned"],
                values["confirmedState"],
                record.arrival_at,
                record.arrival_quantity,
                declared_operator,
                local_operator,
                reason,
                now,
                before_text,
                request_key,
            ),
        )
        return {"outsourcing_ref": ref, "fact_ref": fact_ref}
