"""The one writer of current template hours, inside the caller's write transaction."""

from typing import Any, Dict, Sequence, Tuple

from core.services.process.workflow_state import reset_part_confirmations_from
from data.repositories.workbench_process_hours_repo import WorkbenchProcessHoursRepository


class ProcessTemplateHours:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchProcessHoursRepository(conn)

    def apply_part_changes(self, part_no: str, op_changes: Sequence[Tuple[int, Dict[str, Any]]]) -> None:
        """Write already-diffed non-empty template-hour changes for one part and reset its hours confirmation once."""
        for op_id, changes in op_changes:
            self.repo.update_operation_hours(op_id, changes)
        reset_part_confirmations_from(self.conn, part_no, "hours")

    def revise_current(self, current, values) -> bool:
        """Revise ``current``, a row already read in the caller's write transaction, to ``values``; whether anything
        changed is judged here alone and returned.

        Only the values that differ are written, and only then is the part's hours confirmation reset. The caller's
        write transaction read ``current`` under its lock, so no other writer can have changed the row since."""
        changes = {key: value for key, value in values.items() if current[key] != value}
        if not changes:
            return False
        self.apply_part_changes(current["part_no"], [(current["id"], changes)])
        return True
