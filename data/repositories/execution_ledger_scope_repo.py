"""Read-only lookups binding legacy execution scopes to permanent ledger identities.

Raw tuples are returned; the caller decides whether a scope binding is ambiguous or missing.
"""

from __future__ import annotations

import json
from typing import Any, List, Sequence, Tuple

from .base_repo import BaseRepository


class ExecutionLedgerScopeRepository(BaseRepository):
    def scope_task_rows(self, schedule_ids: Sequence[int]) -> List[Tuple[Any, ...]]:
        """Schedule identity, permanent refs and the operation's actual internal/external source."""
        cursor = self.execute(
            """SELECT s.id, s.version, s.op_id, bo.batch_id,
                s.operation_ref, s.task_ref, h.plan_ref, bo.source,
                s.start_time, s.end_time, s.machine_id, s.operator_id, s.lock_status,
                bo.setup_hours, bo.unit_hours, s.start_us, s.end_us
                FROM Schedule s
                JOIN ScheduleHistory h ON h.version=s.version
                JOIN BatchOperations bo ON bo.id=s.op_id
                JOIN WorkbenchPlanSourceRefs o
                  ON o.ref=s.operation_ref
                 AND o.active=1
                 AND o.source_key=CAST(bo.id AS TEXT)
                WHERE s.id IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(schedule_ids)),),
        )
        return [tuple(row) for row in cursor]
