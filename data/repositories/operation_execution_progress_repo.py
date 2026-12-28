"""在制工序暂停让机（OperationExecutionPauses）、预计完工（OperationFinishEstimates）与批次钉死（Batches.pinned）的唯一仓储。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Collection, Dict, FrozenSet, List, Optional

from data.repositories.base_repo import BaseRepository


@dataclass(frozen=True)
class ExecutionProgressBatch:
    """一次批量读取交出的工序进度事实：最近有效暂停（已排除 cancelled）与预计完工记录（含更新时间）。"""

    latest_pauses: Dict[str, Dict[str, Any]]
    finish_estimates: Dict[str, Dict[str, str]]


class OperationExecutionProgressRepository(BaseRepository):
    """暂停让机、预计完工与批次钉死的持久化原语；业务裁决由服务层持有。"""

    def insert_pause(
        self,
        *,
        pause_ref: str,
        operation_ref: str,
        paused_at: str,
        reason: str,
        local_operator: str,
        declared_operator: str,
        request_key: str,
    ) -> None:
        self.execute(
            """INSERT INTO OperationExecutionPauses (
                   pause_ref, operation_ref, paused_at, reason,
                   local_operator, declared_operator, closed_at, closed_kind, request_key
               ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)""",
            (pause_ref, operation_ref, paused_at, reason, local_operator, declared_operator, request_key),
        )

    def close_pause(self, pause_ref: str, *, closed_at: str, closed_kind: str) -> None:
        """只更新关闭时刻与关闭方式，不触碰不可变身份列。"""
        self.execute(
            "UPDATE OperationExecutionPauses SET closed_at = ?, closed_kind = ? WHERE pause_ref = ?",
            (closed_at, closed_kind, pause_ref),
        )

    def reopen_pause(self, pause_ref: str) -> None:
        """撤销或更正复工报工后，将最近一次暂停恢复为未关闭。"""
        self.execute(
            "UPDATE OperationExecutionPauses SET closed_at = NULL, closed_kind = NULL WHERE pause_ref = ?",
            (pause_ref,),
        )

    def cancel_effective_pauses(self, operation_ref: str, *, closed_at: str) -> None:
        """工序全部报工撤回后，将该工序全部未取消的有效暂停统一置为 cancelled（保留已有关闭时刻）。"""
        self.execute(
            """UPDATE OperationExecutionPauses
               SET closed_at = COALESCE(closed_at, ?), closed_kind = 'cancelled'
               WHERE operation_ref = ? AND (closed_kind IS NULL OR closed_kind != 'cancelled')""",
            (closed_at, operation_ref),
        )

    def upsert_finish_estimate(
        self,
        *,
        operation_ref: str,
        estimated_finish_at: str,
        updated_at: str,
        local_operator: str,
        declared_operator: str,
        request_key: str,
    ) -> None:
        self.execute(
            """INSERT INTO OperationFinishEstimates (
                   operation_ref, estimated_finish_at, updated_at,
                   local_operator, declared_operator, request_key
               ) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(operation_ref) DO UPDATE SET
                   estimated_finish_at = excluded.estimated_finish_at,
                   updated_at = excluded.updated_at,
                   local_operator = excluded.local_operator,
                   declared_operator = excluded.declared_operator,
                   request_key = excluded.request_key""",
            (operation_ref, estimated_finish_at, updated_at, local_operator, declared_operator, request_key),
        )

    def delete_finish_estimates(self, operation_refs: Collection[str]) -> None:
        self.execute(
            "DELETE FROM OperationFinishEstimates WHERE operation_ref IN (SELECT value FROM json_each(?))",
            (json.dumps(list(operation_refs)),),
        )

    def open_pause_ref(self, operation_ref: str) -> Optional[str]:
        """工序当前未关闭暂停的永久编号；无未关闭暂停时返回 None。"""
        value = self.fetchvalue(
            "SELECT pause_ref FROM OperationExecutionPauses WHERE operation_ref = ? AND closed_kind IS NULL",
            (operation_ref,),
        )
        return None if value is None else str(value)

    def previous_effective_pause(self, operation_ref: str, *, exclude_pause_ref: str) -> Optional[Dict[str, Any]]:
        """排除指定暂停后，该工序最近一条未取消的有效暂停记录；无则返回 None。"""
        return self.fetchone(
            """SELECT pause_ref, paused_at, reason, closed_at, closed_kind
               FROM OperationExecutionPauses
               WHERE operation_ref = ?
                 AND pause_ref != ?
                 AND (closed_kind IS NULL OR closed_kind != 'cancelled')
               ORDER BY rowid DESC
               LIMIT 1""",
            (operation_ref, exclude_pause_ref),
        )

    def execution_progress(self, refs: Collection[str]) -> ExecutionProgressBatch:
        """按工序一次批量读取最近有效暂停（已排除 cancelled）、预计完工时刻及更新时间。"""
        encoded = json.dumps(list(refs))
        pause_rows = self.fetchall(
            """SELECT pause_ref, operation_ref, paused_at, reason, closed_at, closed_kind
               FROM (
                   SELECT pause_ref, operation_ref, paused_at, reason, closed_at, closed_kind,
                          ROW_NUMBER() OVER (
                              PARTITION BY operation_ref ORDER BY rowid DESC
                          ) AS rn
                   FROM OperationExecutionPauses
                   WHERE operation_ref IN (SELECT value FROM json_each(?))
                     AND (closed_kind IS NULL OR closed_kind != 'cancelled')
               )
               WHERE rn = 1""",
            (encoded,),
        )
        latest_pauses: Dict[str, Dict[str, Any]] = {
            row["operation_ref"]: {
                "pause_ref": row["pause_ref"],
                "paused_at": row["paused_at"],
                "reason": row["reason"],
                "closed_at": row["closed_at"],
                "closed_kind": row["closed_kind"],
            }
            for row in pause_rows
        }
        estimate_rows = self.fetchall(
            """SELECT operation_ref, estimated_finish_at, updated_at
               FROM OperationFinishEstimates
               WHERE operation_ref IN (SELECT value FROM json_each(?))""",
            (encoded,),
        )
        finish_estimates = {
            row["operation_ref"]: {
                "estimated_finish_at": row["estimated_finish_at"],
                "updated_at": row["updated_at"],
            }
            for row in estimate_rows
        }
        return ExecutionProgressBatch(
            latest_pauses=latest_pauses,
            finish_estimates=finish_estimates,
        )

    def batch_pinned(self, batch_id: str) -> bool:
        return bool(self.fetchvalue("SELECT pinned FROM Batches WHERE batch_id = ?", (batch_id,)))

    def pinned_batch_ids(self, batch_ids: Collection[str]) -> FrozenSet[str]:
        """给定批次中当前已钉死的 batch_id 集合。"""
        rows = self.fetchall(
            "SELECT batch_id FROM Batches WHERE pinned = 1 AND batch_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(batch_ids)),),
        )
        return frozenset(row["batch_id"] for row in rows)

    def active_batches_by_refs(self, refs: Collection[str]) -> Dict[str, Dict[str, Any]]:
        """按永久编号批量读取存活批次的 batch_id 与 pinned。"""
        rows = self.fetchall(
            """SELECT r.ref, b.batch_id, b.pinned
               FROM WorkbenchEntityRefs r
               JOIN Batches b ON b.batch_id = r.entity_key
               WHERE r.ref IN (SELECT value FROM json_each(?))
                 AND r.kind = 'batch'
                 AND +r.active = 1""",
            (json.dumps(list(refs)),),
        )
        return {row["ref"]: row for row in rows}

    def open_pauses_in_batches(self, batch_ids: Collection[str]) -> Dict[str, List[Dict[str, Any]]]:
        """给定批次内当前仍未关闭的暂停让机记录，按 batch_id 分组。"""
        rows = self.fetchall(
            """SELECT bo.batch_id, p.operation_ref, p.pause_ref
               FROM OperationExecutionPauses p
               JOIN WorkbenchPlanSourceRefs psr ON psr.ref = p.operation_ref AND +psr.active = 1
               JOIN BatchOperations bo ON bo.id = CAST(psr.source_key AS INTEGER)
               WHERE p.closed_kind IS NULL
                 AND bo.batch_id IN (SELECT value FROM json_each(?))
               ORDER BY bo.batch_id, bo.seq, bo.id""",
            (json.dumps(list(batch_ids)),),
        )
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["batch_id"], []).append(row)
        return grouped

    def set_batches_pinned(self, batch_ids: Collection[str], pinned: bool) -> None:
        """只写 Batches.pinned，不改动 updated_at 及其他批次字段。"""
        self.execute(
            "UPDATE Batches SET pinned = ? WHERE batch_id IN (SELECT value FROM json_each(?))",
            (int(pinned), json.dumps(list(batch_ids))),
        )
