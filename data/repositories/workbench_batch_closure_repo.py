"""按所选批次读完整关联闭包（批量动作、复制、列表当页与写前准备的关联）、整表读取，以及复制取号用的全库批号。"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence, Set

from .sqlite_rows import raw_table_select_sql
from .workbench_batch_fact_reads import BATCH_FACT_TABLES, BatchFactReads


class WorkbenchBatchClosureRepository(BatchFactReads):
    def _all_outsourcing_receipt_counts(self) -> Dict[str, int]:
        rows = self.fetchall('SELECT batch_ref, COUNT(*) AS cnt FROM "WorkbenchOutsourcingReceipts" GROUP BY batch_ref')
        return {row["batch_ref"]: row["cnt"] for row in rows}

    def whole_tables(self) -> Dict[str, Any]:
        tables: Dict[str, Any] = {
            table: self.fetchall(raw_table_select_sql(table) + " ORDER BY rowid") for table in BATCH_FACT_TABLES
        }
        tables["outsourcing_receipt_counts"] = self._all_outsourcing_receipt_counts()
        return tables

    def closure_batch_tables(
        self,
        target_refs: Sequence[str],
        *,
        include_batch_codes: bool = False,
        readiness: Optional[Mapping[str, Any]] = None,
        inspected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """``target_refs`` 这些批次的完整关联闭包。``readiness`` 与 ``inspected`` 是同一读事务里列表判有效齐套与“工序缺项”
        已读出的 ``material_readiness_tables`` 与 ``gap_check_tables``，覆盖这些批次；给了哪份就从中切出这些批次的物料齐套
        两表，或工序、外协上下文与按实际引用收窄的资源目录，不再读第二遍。"""
        batches, batch_refs = self._active_batches_with_refs(target_refs)
        if not batches:
            empty_tables: Dict[str, Any] = {table: [] for table in BATCH_FACT_TABLES}
            empty_tables["WorkbenchEntityRefs"] = batch_refs
            empty_tables["outsourcing_receipt_counts"] = {}
            if include_batch_codes:
                empty_tables["batch_codes"] = self.batch_codes()
            return empty_tables
        batch_ids = [row["batch_id"] for row in batches]
        part_nos = {row["part_no"] for row in batches}
        tables = self._scoped_relation_tables(
            batches, batch_ids, part_nos, batch_refs, readiness=readiness, inspected=inspected
        )
        if include_batch_codes:
            tables["batch_codes"] = self.batch_codes()
        return tables

    def batch_codes(self) -> Set[str]:
        return {row["batch_id"] for row in self.fetchall('SELECT batch_id FROM "Batches"')}
