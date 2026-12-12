from __future__ import annotations

from typing import Any, Dict, List, Optional


def prefix_op_ids_for_anchors(operations: List[Any], anchors: Dict[Optional[str], int]) -> List[int]:
    """窗口里的工序加上它们的前道。不分件的批次就是工序号不超过窗口里最大号的全部工序；
    分件批次里，分件工序只跟同一件和共同工序走，另一件排在后面的工序不算前道（与排产计算的分件前后关系一致）。"""
    # BatchOperation.batch_id/seq are required (core/models/batch_operation.py; NOT NULL in schema).
    top = max(anchors.values())
    common_bound = max(
        (op.seq for op in operations if op.piece_id is None and op.seq <= top),
        default=anchors.get(None, 0),
    )
    return [
        int(op.id)
        for op in operations
        if op.seq <= (top if op.piece_id is None else max(common_bound, anchors.get(op.piece_id, 0)))
    ]
