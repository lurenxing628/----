from __future__ import annotations

import json
from typing import Any, Collection, Dict

from .base_repo import BaseRepository


class BatchOperationRepository(BaseRepository):
    """批次工序仓库（BatchOperations）。"""

    def update(self, op_id: int, updates: Dict[str, Any]) -> None:
        """
        更新批次工序（允许显式清空字段为 NULL）。

        说明：
        - 只更新 updates 中出现的字段
        - 允许把 machine_id/operator_id/supplier_id/ext_days 等显式清空为 NULL
          （否则 COALESCE 会导致无法“取消选择/清空”）
        """
        set_parts = [f"{k} = ?" for k in updates]
        params = [*updates.values(), op_id]
        sql = f"UPDATE BatchOperations SET {', '.join(set_parts)} WHERE id = ?"
        self.execute(sql, tuple(params))

    def delete_by_ids(self, op_ids: Collection[int]) -> None:
        """按主键删除这些批次工序；它们冻结的外协上下文随外键级联删除，仍被用料绑定的工序由外键拒删。"""
        self.execute(
            "DELETE FROM BatchOperations WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(op_ids)),),
        )
