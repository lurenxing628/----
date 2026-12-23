"""Exact split stages over existing operation identities, never invented piece rows.

A piece represents one item (the execution ledger's existing target contract).
Without another authoritative route model, partial/heterogeneous split stages
cannot prove complete coverage. Each stage is either one common operation or
one operation for every piece; common stages join and then fan out again.
"""

from collections import defaultdict
from typing import Dict, List, NoReturn, Optional

from core.models.workbench_piece_adoption import (
    PieceAdoptionBlocked,
    PieceAdoptionScope,
    PieceOperationWork,
)


def block(code, message, *, batch_id=None) -> NoReturn:
    raise PieceAdoptionBlocked(code, message, batch_id=batch_id)


def batch_piece_work(batch_id, operations, quantity) -> List[PieceOperationWork]:
    """One batch's per-stage ``PieceOperationWork`` rows, in ascending sequence order, not sorted by ``op_id``.

    ``operations`` are all of this batch's stored ``BatchOperations`` mappings and ``quantity`` is its batch quantity.
    Validates the batch's split structure (the piece count equals ``quantity``; each stage is one common operation or
    one operation for every piece) and links every operation to its predecessors, else raises
    ``PieceAdoptionBlocked``."""
    pieces = {op["piece_id"] for op in operations if op["piece_id"] is not None}
    if pieces and len(pieces) != quantity:
        block(
            "piece_scope_incomplete",
            "分件号的个数和批次数量不一致，本次没有采用。请到批次管理核对分件和数量。",
            batch_id=batch_id,
        )
    stages = defaultdict(list)
    for op in operations:
        stages[op["seq"]].append(op)
    # 前沿：连续共同工序之间只是一道工序 ``joined``（批次开头为 None）；进入分件阶段才逐件记 ``by_piece``，
    # 下一道共同工序汇合时收束一次。
    joined: Optional[int] = None
    by_piece: Optional[Dict[str, int]] = None
    result = []
    for seq, stage in sorted(stages.items()):
        if any(op["piece_id"] is None for op in stage):
            op = _common_operation(batch_id, stage)
            op_id = op["id"]
            if by_piece is not None:
                predecessors = tuple(sorted(by_piece.values()))
            else:
                predecessors = () if joined is None else (joined,)
            result.append(PieceOperationWork(op_id, batch_id, None, seq, quantity, predecessors))
            joined, by_piece = op_id, None
        else:
            work, by_piece = _split_stage(batch_id, seq, stage, pieces, joined, by_piece)
            result.extend(work)
    return result


def build_piece_operation_work(operations, quantities) -> List[PieceOperationWork]:
    """``batch_piece_work`` of every batch in ``quantities`` (batch ID -> batch quantity), in batch ID order; every
    batch must have operations. Callers that need a ``PieceAdoptionScope`` assemble it once via
    ``piece_adoption_scope``."""
    by_batch = defaultdict(list)
    for op in operations:
        by_batch[op["batch_id"]].append(op)
    if set(by_batch) != set(quantities):
        block("piece_scope_incomplete", "所选批次里有批次缺工序，本次没有采用。请到批次管理核对本批工序。")
    work: List[PieceOperationWork] = []
    for batch_id, ops in sorted(by_batch.items()):
        work.extend(batch_piece_work(batch_id, ops, quantities[batch_id]))
    return work


def build_piece_adoption_scope(operations, quantities) -> PieceAdoptionScope:
    """Pure adapter usable before computation; it does not prove DB freshness.

    ``operations`` are stored ``BatchOperations`` mappings; ``quantities`` maps every selected batch ID to its batch
    quantity.
    """
    return piece_adoption_scope(build_piece_operation_work(operations, quantities))


def piece_adoption_scope(work) -> PieceAdoptionScope:
    """The scope of these batches' operation work; each batch's work depends only on that batch, so the scope of a
    selection is its batches' work together, in operation id order."""
    return PieceAdoptionScope(tuple(sorted(work, key=lambda item: item.op_id)))


def _common_operation(batch_id, stage):
    if len(stage) != 1:
        block(
            "piece_dependency_ambiguous",
            "同一个工序顺序里既有共同工序又有分件工序，分不清归属，本次没有采用。请到批次管理核对工序顺序。",
            batch_id=batch_id,
        )
    return stage[0]


def _split_stage(batch_id, seq, stage, pieces, joined, by_piece):
    """One operation for every piece, each after that piece's frontier: its last split operation, or ``joined`` when
    the previous stage was common. Returns the stage's work and the advanced per-piece frontier."""
    if len(stage) != len(pieces) or {op["piece_id"] for op in stage} != pieces:
        block(
            "piece_stage_incomplete",
            "分件工序有缺漏或重复，系统不猜工艺路线，本次没有采用。请到批次管理核对本批工序。",
            batch_id=batch_id,
        )
    work, advanced = [], {}
    for op in stage:
        piece_id = op["piece_id"]
        op_id = op["id"]
        previous = joined if by_piece is None else by_piece[piece_id]
        work.append(PieceOperationWork(op_id, batch_id, piece_id, seq, 1, () if previous is None else (previous,)))
        advanced[piece_id] = op_id
    return work, advanced
