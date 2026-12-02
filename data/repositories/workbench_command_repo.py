"""Immutable command receipts stored in the same transaction as business changes."""

from __future__ import annotations

from typing import Any, Dict, NoReturn, Optional, Tuple

from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandOutcome
from core.shared.strict_json import canonical_json

from .base_repo import BaseRepository
from .workbench_trial_repo import HISTORY_REFERENCE_FORMAT, WorkbenchTrialRepository, history_reference


def _corrupt_receipt() -> NoReturn:
    raise ValueError("已保存的命令回执结构不完整。")


class WorkbenchCommandRepository(BaseRepository):
    def get(self, request_key: str) -> Optional[Dict[str, Any]]:
        return self.fetchone("SELECT receipt_ref, action, context_ref, input_json, outcome_json FROM WorkbenchCommandReceipts WHERE request_key = ?", (request_key,))

    def insert(self, *, request_key: str, receipt_ref: str, action: str, context_ref: str,
               input_json: str, outcome: WorkbenchCommandOutcome) -> Tuple[Dict[str, Any], str]:
        payload = outcome.payload()
        stored_payload = payload
        if action == "trial.change":
            # Changes are permanent evidence. Keep this receipt's exact prefix
            # instead of storing every earlier validation body again.
            stored_payload = dict(
                payload,
                data=dict(payload["data"], change_history=history_reference(context_ref, outcome.history_revision)),
            )
        outcome_json = canonical_json(stored_payload)
        row = self.execute(
            """INSERT INTO WorkbenchCommandReceipts
                (request_key, receipt_ref, action, context_ref, input_json, outcome_json)
                VALUES (?, ?, ?, ?, ?, ?)
                RETURNING committed_at_utc""",
            (request_key, receipt_ref, action, context_ref, input_json, outcome_json),
        ).fetchone()
        committed_at_utc = row["committed_at_utc"]
        return {"ok": True, **payload, "receipt_ref": receipt_ref, "replayed": False}, committed_at_utc

    def public_result(self, row: Dict[str, Any]) -> Dict[str, Any]:
        data = read_stored_json(row["outcome_json"], dict)
        if set(data) != {"result", "data", "warnings"}:
            _corrupt_receipt()
        outcome = WorkbenchCommandOutcome(**data).payload()
        if row["action"] == "trial.change":
            value = outcome["data"]["change_history"]
            if type(value) is not dict or value.get("format") != HISTORY_REFERENCE_FORMAT:
                _corrupt_receipt()
            outcome["data"]["change_history"] = WorkbenchTrialRepository(self.conn).public_history(
                value["draft_ref"], through_revision=value["through_revision"]
            )
        return {"ok": True, **outcome, "receipt_ref": row["receipt_ref"], "replayed": True}
