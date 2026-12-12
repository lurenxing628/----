"""The one writer of current template hours, inside the caller's write transaction."""

from typing import Any, Dict, Sequence, Tuple

from data.repositories.workbench_process_hours_repo import WorkbenchProcessHoursRepository


class ProcessTemplateHours:
    def __init__(self, conn):
        self.repo = WorkbenchProcessHoursRepository(conn)

    def apply_part_changes(self, op_changes: Sequence[Tuple[int, Dict[str, Any]]]) -> None:
        """Write already-diffed non-empty template-hour changes; workflow stamps settle afterward."""
        for op_id, changes in op_changes:
            self.repo.update_operation_hours(op_id, changes)

    def revise_current(self, current, values) -> bool:
        """Revise ``current``, a row already read in the caller's write transaction, to ``values``; whether anything
        changed is judged here alone and returned.

        Only the values that differ are written; workflow stamps settle afterward. The caller's write transaction read
        ``current`` under its lock, so no other writer can have changed the row since."""
        changes = {key: value for key, value in values.items() if current[key] != value}
        if not changes:
            return False
        self.apply_part_changes([(current["id"], changes)])
        return True
