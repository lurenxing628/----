"""Remember the scheduling scope and rules (never a run's search depth) without admitting or executing a run."""

from typing import Any, Dict, List, Optional, Tuple

from core.infrastructure.operation_logging import OperationLogger
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_preflight import (
    SCHEDULING_PREFERENCES_ACTION,
    SCHEDULING_PREFERENCES_KEY,
    SCHEDULING_PREFERENCES_SUBJECT,
    admit_scheduling_preferences,
)
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.scheduling_preferences import (
    active_chassis_batch_refs,
    decode_stored_preferences,
    without_batches,
)
from core.shared.strict_json import canonical_json
from data.repositories.system_config_repo import SystemConfigRepository


class SchedulingPreferencesService:
    def __init__(self, conn, logger=None):
        self.conn, self.logger = conn, logger
        self.repo = SystemConfigRepository(conn, logger)

    def _snapshot_parts(self) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any], List[str]]:
        stored = self.repo.get_value(SCHEDULING_PREFERENCES_KEY)
        present = stored is not None
        state = {"present": present, "stored": stored}
        if not present:
            return None, state, active_chassis_batch_refs(self.conn)
        raw_input = decode_stored_preferences(stored)
        return raw_input, state, active_chassis_batch_refs(self.conn)

    def snapshot(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        raw_input, state, chassis_batch_refs = self._snapshot_parts()
        public_input = None if raw_input is None else without_batches(raw_input, chassis_batch_refs)
        return {"input": public_input, "chassis_batch_refs": chassis_batch_refs}, state

    def save(self, value, *, request_key, admit_context):
        normalized = admit_scheduling_preferences(value)

        def guard(ticket):
            raw_input, state, chassis_batch_refs = self._snapshot_parts()
            ticket.confirm(state)
            return raw_input, chassis_batch_refs

        def mutate(before):
            raw_before, chassis_batch_refs = before
            target = without_batches(normalized, chassis_batch_refs)
            if raw_before == target:
                return WorkbenchCommandOutcome("unchanged", {"input": target, "audit_persisted": False})
            self.repo.set(SCHEDULING_PREFERENCES_KEY, canonical_json({"version": 1, "input": target}))
            OperationLogger(self.conn, self.logger).info(
                module="scheduling",
                action="workbench_scheduling_preferences_save",
                target_type="system_config",
                target_id=SCHEDULING_PREFERENCES_KEY,
                detail={"before": raw_before, "after": target},
                raise_on_fail=True,
            )
            return WorkbenchCommandOutcome("committed", {"input": target, "audit_persisted": True})

        return WorkbenchCommandService(self.conn, self.logger).execute(
            request_key=request_key,
            action=SCHEDULING_PREFERENCES_ACTION,
            context_ref=SCHEDULING_PREFERENCES_SUBJECT,
            normalized_input=normalized,
            admit_ticket=lambda: admit_context(SCHEDULING_PREFERENCES_SUBJECT, SCHEDULING_PREFERENCES_ACTION),
            guard=guard,
            mutate=mutate,
        )
