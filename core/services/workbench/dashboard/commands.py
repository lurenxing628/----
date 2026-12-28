"""Dashboard disposition: the target item's source closure is read in a short read transaction; with the read
budget still held it is projected and judged, and a changed handling is encoded and sized for storage. Under
BEGIN IMMEDIATE the encoded rows are written only while the database is unchanged since that read
(``WorkbenchCommandService.execute_prefetched``); nothing is re-read, re-projected or re-encoded under the write lock.
"""

import getpass
import uuid
from datetime import datetime
from typing import Any, Callable, ContextManager, Dict, Mapping, Tuple

from core.models.enums import DASHBOARD_HANDLING_ACTION_VALUES
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_dashboard import parse_dashboard_item_ref
from core.models.workbench_dashboard_input import next_handling, normalize_input
from core.services.workbench import messages
from core.services.workbench.command_prefetch import revision_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS
from data.repositories.workbench_dashboard_repo import encode_handling_change

from .service import WorkbenchDashboardService

_EXPECTED_BASELINE_KEYS = (
    "expected_handling_revision",
    "expected_source_state",
    "expected_risk_code",
    "expected_source_digest",
)
_SOURCE_STATES = frozenset(("current", "not_currently_evaluated"))


def _admit_baseline(payload: Mapping[str, Any]) -> Tuple[Tuple[int, str, str, str], Dict[str, Any]]:
    if type(payload) is not dict or any(key not in payload for key in _EXPECTED_BASELINE_KEYS):
        raise WorkbenchCommandRejected("invalid_input", "提交内容不完整或有无效项，请刷新页面后重试。", 400)
    rev = payload["expected_handling_revision"]
    source_state = payload["expected_source_state"]
    risk_code = payload["expected_risk_code"]
    source_digest = payload["expected_source_digest"]
    if (
        type(rev) is not int
        or rev < 0
        or type(source_state) is not str
        or source_state not in _SOURCE_STATES
        or type(risk_code) is not str
        or not risk_code
        or type(source_digest) is not str
        or len(source_digest) != 64
    ):
        raise WorkbenchCommandRejected("stale_write", messages.STALE)
    handling_payload = {key: value for key, value in payload.items() if key not in _EXPECTED_BASELINE_KEYS}
    return (rev, source_state, risk_code, source_digest), handling_payload


class WorkbenchDashboardCommandService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None):
        self.conn = conn
        self.clock = clock
        self.reader = WorkbenchDashboardService(conn)
        self.commands = WorkbenchCommandService(conn)
        self.actor_provider = actor_provider or getpass.getuser

    def _prefetch(self, action, item_ref, identity, expected_baseline, normalized, admission):
        """读额度内完成写锁前的全部准备：读事务里先读目标条目状态定住读快照，再取一次时钟，接着读它的来源闭包并记下库版本；
        出了读事务投影、核对四元组基线、算出新处置并取本机操作人，处置有变化时把要落库的文本编码好并核过体积。"""
        with admission():
            with self.reader.read_snapshot():
                saved = self.reader.load_saved_state(item_ref)
                now = self.clock().replace(microsecond=0)
                captured = self.reader.load_command_item(item_ref, identity, now, saved=saved, include_diagnosis=False)
                stamp = revision_stamp(self.conn, DASHBOARD_SOURCE_KEYS)
            item = self.reader.project_command_item(captured)
            if item["_baseline"] != expected_baseline:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            outcome = next_handling(action, item["_handling"], normalized, now)
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip():
                raise RuntimeError("Server local operator is required")
            change = encode_handling_change(item, identity, outcome.handling) if outcome.changed else None
        return (outcome.handling, change, now, actor), stamp

    def execute(self, action, item_ref, payload, *, request_key, admission: Callable[[], ContextManager]):
        """admission: the read-budget slot, held through the whole prefetch and never under the write lock."""
        if action not in DASHBOARD_HANDLING_ACTION_VALUES:
            raise WorkbenchCommandRejected("invalid_input", "未知处置动作。", 400)
        identity = parse_dashboard_item_ref(item_ref)
        expected_baseline, handling_payload = _admit_baseline(payload)
        normalized = normalize_input(action, handling_payload)
        receipt_ref = uuid.uuid4().hex
        return self.commands.execute_prefetched(
            action="dashboard." + action,
            prefetch=lambda: self._prefetch(action, item_ref, identity, expected_baseline, normalized, admission),
            confirm_in_lock=lambda _prepared: None,
            mutate=self._mutate(action, item_ref, request_key, receipt_ref),
            receipt_ref=receipt_ref,
        )

    def _mutate(self, action, item_ref, request_key, receipt_ref):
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
                receipt_ref=receipt_ref,
                now=now,
            )
            return WorkbenchCommandOutcome(
                "committed", {"item_ref": item_ref, "handling": handling, "history_ref": history_ref}
            )

        return mutate
