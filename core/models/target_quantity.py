"""工序目标数量的唯一规则：分件工序每件目标 1 件，整批工序目标为批次数量，依据随之是分件或整批。

排产算法（排槽与标准工时）、报工台账（目标与剩余量）、受理与试调的目标核对都从这里取数量和依据；
仓储 SQL 聚合的同构写法见 ``data/repositories/sqlite_rows.sql_target_quantity_expr``。
"""

from typing import Optional, Tuple, TypeVar, Union

from core.models.enums import OperationQuantityBasis

_BatchQuantity = TypeVar("_BatchQuantity")


def target_quantity(piece_id: Optional[str], batch_quantity: _BatchQuantity) -> Tuple[str, Union[int, _BatchQuantity]]:
    """返回 ``(数量依据, 目标数量)``。

    ``batch_quantity`` 是所属批次的数量，现有批次由 ``Batches.quantity`` 表约束保证为正整数；报工台账读已删除工序的
    身份行时连不上批次，整批目标随之为空，由台账标成“目标数量缺失”。
    """
    if piece_id is not None:
        return OperationQuantityBasis.PIECE.value, 1
    return OperationQuantityBasis.BATCH.value, batch_quantity
