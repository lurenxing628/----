from __future__ import annotations

from typing import Optional, cast

from .base_repo import BaseRepository


class BatchMaterialRepository(BaseRepository):
    """批次物料需求仓库（BatchMaterials）。"""

    def copy_requirements(self, target_batch_id, operation_map, *, requirements):
        """Copy demand and exact use-operation binding, never another batch's arrivals.

        operation_map 覆盖源批次全部工序；用料绑定的各写入口只绑本批整批工序，每条需求的使用工序都在其中。
        复制出的新批物料保持未复核 ``(NULL, 0)``。
        """
        from .batch_material_stage_repo import BatchMaterialStageRepository
        stages = BatchMaterialStageRepository(self.conn)
        for row in requirements:
            created_id = self.add(
                target_batch_id,
                row["material_id"],
                required_qty=row["required_qty"],
                available_qty=0,
                ready_status="no",
                reviewed_batch_quantity=None,
                quantity_review_required=0,
            )
            if row["operation_id"] is not None:
                stages.bind(created_id, operation_map[row["operation_id"]])

    def add(
        self,
        batch_id: str,
        material_id: str,
        *,
        required_qty: float,
        available_qty: float,
        ready_status: str,
        reviewed_batch_quantity: Optional[int],
        quantity_review_required: int,
    ) -> int:
        """新增一条需求，核对状态与 ``update_qty`` 同样由调用方写明：已核对 ``(批次数量, 0)``、未核对 ``(NULL, 0)``、
        待复核 ``(NULL, 1)``。"""
        cur = self.execute(
            """
            INSERT INTO BatchMaterials (
                batch_id, material_id, required_qty, available_qty, ready_status,
                reviewed_batch_quantity, quantity_review_required
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                material_id,
                required_qty,
                available_qty,
                ready_status,
                reviewed_batch_quantity,
                quantity_review_required,
            ),
        )
        return cast(int, cur.lastrowid)

    def update_qty(
        self,
        bm_id: int,
        *,
        required_qty: float,
        available_qty: float,
        ready_status: str,
        reviewed_batch_quantity: Optional[int],
        quantity_review_required: int,
    ) -> None:
        self.execute(
            "UPDATE BatchMaterials SET required_qty = ?, available_qty = ?, ready_status = ?, "
            "reviewed_batch_quantity = ?, quantity_review_required = ? WHERE id = ?",
            (
                required_qty,
                available_qty,
                ready_status,
                reviewed_batch_quantity,
                quantity_review_required,
                bm_id,
            ),
        )

    def mark_reviewed(self, bm_id: int, batch_quantity: int) -> None:
        self.execute(
            "UPDATE BatchMaterials SET reviewed_batch_quantity = ?, quantity_review_required = 0 WHERE id = ?",
            (batch_quantity, bm_id),
        )

    def mark_quantity_review_required(self, batch_id: str) -> None:
        """批次改量后将本批已有物料需求全部置为改量待复核 ``(NULL, 1)``。"""
        self.execute(
            "UPDATE BatchMaterials SET reviewed_batch_quantity = NULL, quantity_review_required = 1 WHERE batch_id = ?",
            (batch_id,),
        )

    def delete(self, bm_id: int) -> None:
        self.execute("DELETE FROM BatchMaterials WHERE id = ?", (bm_id,))

    def delete_by_batch(self, batch_id: str) -> None:
        """删批前清掉本批全部物料需求；到料与使用工序绑定随需求级联删除，之后删批不会再撞上使用工序的外键。"""
        self.execute("DELETE FROM BatchMaterials WHERE batch_id = ?", (batch_id,))

