"""Dashboard disposition: the target item's source closure is read in a short read transaction; with the read
budget still held it is projected and judged, and a changed handling is encoded and sized for storage. Under
BEGIN IMMEDIATE the encoded rows and the receipt are written only while the database is unchanged since that read
(``WorkbenchCommandService.execute_prefetched``); nothing is re-read, re-projected or re-encoded under the write lock.
"""

import getpass
from datetime import datetime
from typing import Callable, ContextManager

from core.models.enums import DASHBOARD_HANDLING_ACTION_VALUES
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_dashboard import parse_dashboard_item_ref
from core.models.workbench_dashboard_input import next_handling, normalize_input
from core.services.workbench.command_prefetch import revision_stamp
from core.services.workbench.commands import WorkbenchCommandService, current_command_receipt_ref
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS
from data.repositories.workbench_dashboard_repo import encode_handling_change

from .service import WorkbenchDashboardService


class WorkbenchDashboardCommandService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None):
        self.conn = conn
        self.clock = clock
        self.reader = WorkbenchDashboardService(conn)
        self.commands = WorkbenchCommandService(conn)
        self.actor_provider = actor_provider or getpass.getuser

    def _prefetch(self, ticket, action, item_ref, identity, normalized, admission):
        """读额度内完成写锁前的全部准备：读事务里先读目标条目状态定住读快照，再取一次时钟，接着读它的来源闭包并记下库版本；
        出了读事务投影、核对写票据、算出新处置并取本机操作人，处置有变化时把要落库的文本编码好并核过体积。"""
        with admission():
            with self.reader.read_snapshot():
                saved = self.reader.load_saved_state(item_ref)
                now = self.clock().replace(microsecond=0)
                captured = self.reader.load_command_item(item_ref, identity, now, saved=saved, include_diagnosis=False)
                stamp = revision_stamp(self.conn, DASHBOARD_SOURCE_KEYS)
            item = self.reader.project_command_item(captured)
            ticket.confirm(item["_guard"])
            outcome = next_handling(action, item["_handling"], normalized, now)
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip():
                raise RuntimeError("Server local operator is required")
            change = encode_handling_change(item, outcome.handling) if outcome.changed else None
        return (outcome.handling, change, now, actor), stamp

    def execute(
        self, action, item_ref, payload, *, request_key, admit_context, admission: Callable[[], ContextManager]
    ):
        """admission: the read-budget slot, held through the whole prefetch and never under the write lock."""
        if action not in DASHBOARD_HANDLING_ACTION_VALUES:
            raise WorkbenchCommandRejected("invalid_input", "未知处置动作。", 400)
        identity = parse_dashboard_item_ref(item_ref)
        normalized = normalize_input(action, payload)
        intent = {
            "request_key": request_key,
            "action": "dashboard." + action,
            "context_ref": item_ref,
            "normalized_input": normalized,
        }
        return self.commands.execute_prefetched(
            **intent,
            admit_ticket=lambda: admit_context(item_ref, action),
            prefetch=lambda ticket: self._prefetch(ticket, action, item_ref, identity, normalized, admission),
            confirm_in_lock=lambda ticket: ticket.confirm_live(),
            mutate=self._mutate(action, item_ref, request_key),
        )

    def _mutate(self, action, item_ref, request_key):
        def mutate(prepared):
            handling, change, now, actor = prepared
            if change is None:
                return WorkbenchCommandOutcome(
                    "unchanged", {"item_ref": item_ref, "handling": handling, "history_ref": None}
                )
            history_ref = self.reader.repo.append(
                change,
                actor=actor,
                action=action,
                request_key=request_key,
                receipt_ref=current_command_receipt_ref(),
                now=now,
            )
            return WorkbenchCommandOutcome(
                "committed", {"item_ref": item_ref, "handling": handling, "history_ref": history_ref}
            )

        return mutate
