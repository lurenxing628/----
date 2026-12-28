"""One SQLite transaction owns all eight maintenance values, audit and config-digest optimistic lock."""

import hashlib
from typing import Any, Dict, Tuple

from core.infrastructure.operation_logging import OperationLogger
from core.models.content import content_text
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_system import CONFIG_FIELDS, config_input
from core.services.system.system_config_service import SystemConfigService, config_fields_projection
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.messages import STALE


def _config_digest(stored: Dict[str, Any]) -> str:
    return hashlib.sha256(content_text(stored).encode("utf-8")).hexdigest()


def admit_config_save(raw_values: object) -> Tuple[Dict[str, Any], str]:
    if type(raw_values) is not dict or "expected_config_digest" not in raw_values:
        raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
    expected_digest = raw_values["expected_config_digest"]
    if type(expected_digest) is not str or len(expected_digest) != 64:
        raise WorkbenchCommandRejected("stale_write", STALE)
    values = config_input({key: item for key, item in raw_values.items() if key != "expected_config_digest"})
    return values, expected_digest


class SystemConfigWorkspace:
    def __init__(self, conn, logger, keep_days):
        self.conn = conn
        self.logger = logger
        self.keep_days = keep_days
        self.service = SystemConfigService(conn, logger=logger)

    def snapshot(self) -> Tuple[Dict[str, Any], str]:
        snapshot, raw = self.service.snapshot_with_storage(self.keep_days)
        stored = {key: raw.get(key) for key in CONFIG_FIELDS}
        values, defaulted_fields = config_fields_projection(snapshot, raw)
        return {"values": values, "stored_values": stored, "defaulted_fields": defaulted_fields}, _config_digest(stored)

    def save_admitted(
        self,
        *,
        values,
        expected_config_digest: str,
        window,
    ):
        commands = WorkbenchCommandService(self.conn, self.logger)

        def mutate(before):
            if before["values"] == values and not before["defaulted_fields"]:
                return WorkbenchCommandOutcome("unchanged", {"config": before, "audit_persisted": False})
            encoded = {key: str(value) for key, value in values.items()}
            for key, stored_value in encoded.items():
                if before["stored_values"][key] != stored_value:
                    self.service.repo.set(key, stored_value)
            after = {"values": values, "stored_values": encoded, "defaulted_fields": []}
            OperationLogger(self.conn, self.logger).info(
                module="system",
                action="workbench_config_save",
                target_type="system_config",
                detail={"before": before["stored_values"], "after": after["stored_values"]},
                raise_on_fail=True,
            )
            return WorkbenchCommandOutcome("committed", {"config": after, "audit_persisted": True})

        with window():
            return commands.execute(
                action="system.config.save",
                guard=lambda: self.check(expected_config_digest),
                mutate=mutate,
            )

    def check(self, expected_digest: str):
        current, current_digest = self.snapshot()
        if current_digest != expected_digest:
            raise WorkbenchCommandRejected("stale_write", STALE)
        return current
