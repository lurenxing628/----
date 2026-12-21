"""Delivery-owned plan rows: a published version's own rows of the selected batches, never live batch tables."""

from __future__ import annotations

from typing import Any, Dict, List, Sequence

from .base_repo import BaseRepository
from .schedule_plan_query_repo import schedule_batch_in_sql


class WorkbenchPlanDeliveryRepository(BaseRepository):
    def list_batch_rows(self, version: int, batch_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """``version``'s plan rows of ``batch_ids`` in ``(start_us, id)`` order, only the columns delivery reads.

        The rows are found by the ``Schedule(version, batch_id)`` index and then sorted: the unary ``+`` keeps SQLite
        from walking the whole version along ``(version, start_us, id)`` just to skip sorting these batches' rows."""
        batch_sql, batch_params = schedule_batch_in_sql(batch_ids)
        return self.fetchall(
            "SELECT s.id, s.task_ref, s.batch_id, s.operation_ref, s.start_us, s.end_us, s.basis_kind "
            f"FROM Schedule s WHERE s.version = ? AND {batch_sql} ORDER BY +s.start_us, s.id",
            (version, *batch_params),
        )

    def list_version_diagnosis_rows(self, version: int) -> List[Dict[str, Any]]:
        """``version``'s complete schedule rows for narrow-window delay diagnosis occupancy & reservation completeness."""
        return self.fetchall(
            "SELECT s.id, s.task_ref, s.batch_id, s.operation_ref, s.seq, s.op_type_name, s.piece_id, "
            "s.source, s.start_us, s.end_us, s.machine_id, s.machine_ref, s.machine_label, "
            "s.operator_id, s.operator_ref, s.operator_label, s.supplier_id, "
            "s.retention_reason, s.basis_kind, s.entry_report_ref, s.exit_report_ref, "
            "s.pause_ref, s.first_actual_start_us, s.setup_us, s.unit_us, s.quantity, s.remaining_quantity "
            "FROM Schedule s WHERE s.version = ? ORDER BY s.start_us, s.id",
            (int(version),),
        )

    def list_version_deferred_rows(self, version: int) -> List[Dict[str, Any]]:
        """``version``'s frozen deferred operations (``ScheduleDeferredOperations``) in batch and sequence order."""
        return self.fetchall(
            "SELECT operation_ref, batch_ref, batch_id, seq, op_type_name, piece_id, reason "
            "FROM ScheduleDeferredOperations WHERE version = ? ORDER BY batch_id, seq, operation_ref",
            (int(version),),
        )
