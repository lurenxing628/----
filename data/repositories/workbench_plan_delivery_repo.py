"""Delivery-owned related facts; the plan context owns captured arrangements."""

from __future__ import annotations

import json
from typing import Any, Collection, Dict, List, Optional, Sequence, Tuple

from .schedule_plan_query_repo import SchedulePlanQueryRepository

_DELIVERY_OPERATIONS_AND_TASKS_SQL = (
    "SELECT bo.batch_id, bo.id AS op_id, s.id, s.task_ref, s.start_us, s.end_us, s.basis_kind "
    "FROM json_each(?) AS j "
    "CROSS JOIN BatchOperations bo ON bo.batch_id = j.value "
    "LEFT JOIN Schedule s ON s.version = ? AND s.op_id = bo.id"
)


class WorkbenchPlanDeliveryRepository(SchedulePlanQueryRepository):
    def list_batches_by_ids(self, batch_ids: Sequence[str]) -> List[Dict[str, Any]]:
        if not batch_ids:
            return []
        return self.fetchall(
            "SELECT b.batch_id, b.part_no, b.part_name, b.quantity, b.priority, "
            "+b.due_date AS due_date, r.ref AS batch_ref "
            "FROM Batches b "
            "CROSS JOIN WorkbenchEntityRefs r "
            "ON r.kind = 'batch' AND r.active = 1 AND r.entity_key = b.batch_id "
            "WHERE b.batch_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(batch_ids)),),
        )

    def list_batch_operations_by_ids(self, batch_ids: Sequence[str]) -> List[Dict[str, Any]]:
        return self.fetchall(
            "SELECT id AS op_id, batch_id FROM BatchOperations "
            "WHERE batch_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(batch_ids)),),
        )

    def list_delivery_operations_and_tasks(
        self,
        version: int,
        batch_ids: Sequence[str],
        *,
        schedule_limit: Optional[int] = None,
    ) -> Tuple[Dict[str, List[int]], List[Dict[str, Any]]]:
        operations: Dict[str, List[int]] = {batch_id: [] for batch_id in batch_ids}
        schedule_rows: List[Dict[str, Any]] = []
        cursor = self.execute(
            _DELIVERY_OPERATIONS_AND_TASKS_SQL,
            (json.dumps(list(batch_ids)), int(version)),
        )
        for row in cursor:
            operations[row["batch_id"]].append(row["op_id"])
            if row["task_ref"] is not None:
                schedule_rows.append(dict(row))
                if schedule_limit is not None and len(schedule_rows) >= schedule_limit:
                    cursor.close()
                    return operations, schedule_rows
        schedule_rows.sort(key=lambda row: (row["start_us"], row["id"]))
        return operations, schedule_rows

    def list_operation_batch_ids(self, operation_ids: Collection[int]) -> List[Dict[str, Any]]:
        return self.fetchall(
            "SELECT id AS op_id, batch_id FROM BatchOperations WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(operation_ids)),),
        )
