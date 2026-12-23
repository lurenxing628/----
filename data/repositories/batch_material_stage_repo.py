"""Persist explicit operation binding and dated quantities; no readiness ruling."""

import json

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

    def replace_arrivals(self, requirement_id, arrivals):
        self.execute("DELETE FROM BatchMaterialArrivals WHERE requirement_id=?", (requirement_id,))
        for row in arrivals:
            self.execute(
                "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES(?,?,?)",
                (requirement_id, row["arrival_date"], row["quantity"]),
            )

    def record_split(self, source, child, original, quantity, day):
        self.execute(
            "INSERT INTO BatchQuantitySplits(source_batch_id,child_batch_id,original_quantity,split_quantity,allocation_date) VALUES(?,?,?,?,?)",
            (source, child, original, quantity, day),
        )

    def delete_split(self, child):
        """撤销拆批：删掉 ``child`` 作为拆出的卡的那条拆批关系（每张卡只有一条，见 ``child_batch_id`` 唯一约束）。"""
        self.execute("DELETE FROM BatchQuantitySplits WHERE child_batch_id=?", (child,))
