"""Remember the scheduling scope and rules (never a run's search depth) without admitting or executing a run."""

import hashlib
from typing import Any, Dict, List, Optional, Tuple

from core.infrastructure.operation_logging import OperationLogger
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_preflight import (
    SCHEDULING_PREFERENCES_ACTION,
    SCHEDULING_PREFERENCES_KEY,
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

_PREFERENCES_STALE = "本页数据已过期，排产范围还没有保存。请刷新页面后重新选择。"


def _config_digest(state: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(state).encode("utf-8")).hexdigest()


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

    def snapshot(self) -> Tuple[Dict[str, Any], str]:
        raw_input, state, chassis_batch_refs = self._snapshot_parts()
        public_input = None if raw_input is None else without_batches(raw_input, chassis_batch_refs)
        return {"input": public_input, "chassis_batch_refs": chassis_batch_refs}, _config_digest(state)

    def save(self, value):
        if type(value) is not dict or "expected_config_digest" not in value:
            raise WorkbenchCommandRejected("invalid_input", "排产范围的保存内容不完整或有多余项。", 400)
        expected_digest = value["expected_config_digest"]
        if type(expected_digest) is not str or len(expected_digest) != 64:
            raise WorkbenchCommandRejected("stale_write", _PREFERENCES_STALE)
        normalized = admit_scheduling_preferences(
            {key: item for key, item in value.items() if key != "expected_config_digest"}
        )

        def guard():
            raw_input, state, chassis_batch_refs = self._snapshot_parts()
            if _config_digest(state) != expected_digest:
                raise WorkbenchCommandRejected("stale_write", _PREFERENCES_STALE)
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
            action=SCHEDULING_PREFERENCES_ACTION,
            guard=guard,
            mutate=mutate,
        )
