"""Persist explicit operation binding and dated quantities; no readiness ruling."""

from __future__ import annotations

import json
from typing import Any, List, Mapping, Sequence, cast

from .base_repo import BaseRepository


class BatchMaterialStageRepository(BaseRepository):
    def unbind(self, requirement_ids):
        """解除这些物料需求的使用工序绑定（解除后按开工前用料）。"""
        self.execute(
            "DELETE FROM BatchMaterialStages WHERE requirement_id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(requirement_ids)),),
        )

    def bind(self, requirement_id, operation_id):
        """把一条尚未绑定的物料需求绑到使用工序上。"""
        self.execute(
            "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES(?,?)", (requirement_id, operation_id)
        )

    def replace_operation(self, requirement_id, operation_id):
        """改绑一条需求的使用工序；``operation_id`` 为空表示改为开工前用料。"""
        self.unbind((requirement_id,))
        if operation_id is not None:
            self.bind(requirement_id, operation_id)

    def insert_arrivals(self, requirement_id: int, arrivals: Sequence[Mapping[str, Any]]) -> List[int]:
        created_ids: List[int] = []
        for row in arrivals:
            qty = row["qty"]
            cur = self.execute(
                "INSERT INTO BatchMaterialArrivals("
                "requirement_id,arrival_date,qty_micro,qty_rem,qty_den,origin_id"
                ") VALUES(?,?,?,?,?,?)",
                (requirement_id, row["arrival_date"], qty.micro, qty.rem, qty.den, row["origin_id"]),
            )
            created_ids.append(cast(int, cur.lastrowid))
        return created_ids

    def set_arrival_origin(self, arrival_id: int, origin_id: int) -> None:
        self.execute("UPDATE BatchMaterialArrivals SET origin_id=? WHERE id=?", (origin_id, arrival_id))

    def sync_arrivals(
        self,
        requirement_id: int,
        old_rows: Sequence[Mapping[str, Any]],
        new_rows: Sequence[Mapping[str, Any]],
    ) -> bool:
        old_by_id = {row["id"]: row for row in old_rows}
        keep_ids = {row["id"] for row in new_rows if row["id"] is not None}
        remove_ids = [rid for rid in old_by_id if rid not in keep_ids]
        if remove_ids:
            self.execute(
                "DELETE FROM BatchMaterialArrivals WHERE requirement_id=? AND id IN (SELECT value FROM json_each(?))",
                (requirement_id, json.dumps(remove_ids)),
            )

        updated = False
        inserted_rows: List[Mapping[str, Any]] = []
        for row in new_rows:
            row_id = row["id"]
            if row_id is None:
                inserted_rows.append(row)
                continue
            prev = old_by_id[row_id]
            if (row["arrival_date"], row["qty"], row["origin_id"]) != (
                prev["arrival_date"],
                prev["qty"],
                prev["origin_id"],
            ):
                qty = row["qty"]
                self.execute(
                    "UPDATE BatchMaterialArrivals SET arrival_date=?, qty_micro=?, qty_rem=?, qty_den=?, origin_id=? "
                    "WHERE id=? AND requirement_id=?",
                    (row["arrival_date"], qty.micro, qty.rem, qty.den, row["origin_id"], row_id, requirement_id),
                )
                updated = True

        if inserted_rows:
            self.insert_arrivals(requirement_id, inserted_rows)

        return bool(remove_ids or updated or inserted_rows)

    def record_split(self, source, child, original, quantity, day):
        self.execute(
            "INSERT INTO BatchQuantitySplits(source_batch_id,child_batch_id,original_quantity,split_quantity,allocation_date) VALUES(?,?,?,?,?)",
            (source, child, original, quantity, day),
        )

    def delete_split(self, child):
        """撤销拆批：删掉 ``child`` 作为拆出的卡的那条拆批关系（每张卡只有一条，见 ``child_batch_id`` 唯一约束）。"""
        self.execute("DELETE FROM BatchQuantitySplits WHERE child_batch_id=?", (child,))
