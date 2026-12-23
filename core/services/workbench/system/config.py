"""One SQLite transaction owns all eight maintenance values, audit and receipt."""

from core.infrastructure.operation_logging import OperationLogger
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_system import CONFIG_FIELDS, config_input
from core.services.system.system_config_service import SystemConfigService, config_fields_projection
from core.services.workbench.commands import (
    AdmittedTicket,
    PreparedCommandIntent,
    WorkbenchCommandService,
    admit_command_intent,
)
from core.services.workbench.messages import STALE


def admit_config_save(raw_values):
    values = config_input(raw_values)
    intent = admit_command_intent(
        action="system.config.save",
        context_ref="system-maintenance-config",
        normalized_input=values,
    )
    return values, intent


class SystemConfigWorkspace:
    def __init__(self, conn, logger, keep_days):
        self.conn = conn
        self.logger = logger
        self.keep_days = keep_days
        self.service = SystemConfigService(conn, logger=logger)

    def snapshot(self):
        snapshot, raw = self.service.snapshot_with_storage(self.keep_days)
        stored = {key: raw.get(key) for key in CONFIG_FIELDS}
        values, defaulted_fields = config_fields_projection(snapshot, raw)
        return {"values": values, "stored_values": stored, "defaulted_fields": defaulted_fields}, content_text(stored)

    def save_admitted(
        self,
        *,
        request_key,
        values,
        intent: PreparedCommandIntent,
        admit_ticket,
        window,
        guard,
    ):
        commands = WorkbenchCommandService(self.conn, self.logger)
        replayed = commands.replay_prepared(request_key=request_key, intent=intent)
        if replayed is not None:
            return replayed
        admitted = commands.admit_ticket_or_replay(
            request_key=request_key,
            intent=intent,
            admit_ticket=admit_ticket,
        )
        if not isinstance(admitted, AdmittedTicket):
            return admitted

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

        with window() as window_state:
            return commands.execute_prepared(
                request_key=request_key,
                intent=intent,
                admitted_ticket=admitted,
                guard=lambda ticket: guard(window_state, ticket),
                mutate=mutate,
            )

    def check(self, fingerprint):
        current, revision = self.snapshot()
        if revision != fingerprint:
            raise WorkbenchCommandRejected("stale_write", STALE)
        return current
