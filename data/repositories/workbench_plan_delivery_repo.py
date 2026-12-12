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
