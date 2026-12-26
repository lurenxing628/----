"""Immutable command receipts stored in the same transaction as business changes."""

from __future__ import annotations

from typing import Any, Dict, NoReturn, Optional, Tuple

from core.models.content import read_stored_json
from core.models.workbench_command import COMMAND_OUTCOME_RESULTS, WorkbenchCommandOutcome
from core.shared.strict_json import canonical_json

from .base_repo import BaseRepository


def _corrupt_receipt() -> NoReturn:
    raise ValueError("已保存的命令回执结构不完整。")


class WorkbenchCommandRepository(BaseRepository):
    def get(self, request_key: str) -> Optional[Dict[str, Any]]:
        return self.fetchone(
            "SELECT receipt_ref, action, context_ref, input_json, outcome_json FROM WorkbenchCommandReceipts WHERE request_key = ?",
            (request_key,),
        )

    def insert(
        self,
        *,
        request_key: str,
        receipt_ref: str,
        action: str,
        context_ref: str,
        input_json: str,
        outcome: WorkbenchCommandOutcome,
    ) -> Tuple[Dict[str, Any], str]:
        # 回执原样存下首发响应：同一操作编号重放读回的就是这一份。
        payload = outcome.payload()
        row = self.execute(
            """INSERT INTO WorkbenchCommandReceipts
                (request_key, receipt_ref, action, context_ref, input_json, outcome_json)
                VALUES (?, ?, ?, ?, ?, ?)
                RETURNING committed_at_utc""",
            (request_key, receipt_ref, action, context_ref, input_json, canonical_json(payload)),
        ).fetchone()
        committed_at_utc = row["committed_at_utc"]
        return {"ok": True, **payload, "receipt_ref": receipt_ref, "replayed": False}, committed_at_utc

    def public_result(self, row: Dict[str, Any]) -> Dict[str, Any]:
        data = read_stored_json(row["outcome_json"], dict)
        if not (
            set(data) == {"result", "data", "warnings"}
            and data["result"] in COMMAND_OUTCOME_RESULTS
            and type(data["warnings"]) is list
        ):
            _corrupt_receipt()
        return {"ok": True, **data, "receipt_ref": row["receipt_ref"], "replayed": True}

    def delete_expired_receipts(self, *, cutoff_utc: str, keep_recent: int, limit: int) -> int:
        """限量删除早于 ``cutoff_utc``（UTC ``T...Z`` 文本）的过期命令回执，按提交顺序保底保留最新
        ``keep_recent`` 条（须 >= 1），并排除 ``WorkbenchRunJobs`` 处于 ``queued`` / ``running`` 活跃态的请求键。"""
        return self.execute(
            """DELETE FROM WorkbenchCommandReceipts
            WHERE request_key IN (
                SELECT r.request_key
                FROM WorkbenchCommandReceipts r
                WHERE r.committed_at_utc < ?
                  AND (r.committed_at_utc, r.request_key) < (
                      SELECT committed_at_utc, request_key
                      FROM WorkbenchCommandReceipts
                      ORDER BY committed_at_utc DESC, request_key DESC
                      LIMIT 1 OFFSET ?
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM WorkbenchRunJobs j
                      WHERE j.request_key = r.request_key
                        AND j.state IN ('queued', 'running')
                  )
                ORDER BY r.committed_at_utc, r.request_key
                LIMIT ?
            )""",
            (cutoff_utc, keep_recent - 1, limit),
        ).rowcount
