from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.algorithm_contracts.material_release import bound_violation_code, window_deadline_label
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithm_contracts.value_domains import EXTERNAL, MERGED
from core.algorithm_runtime.algo_stats import increment_counter
from core.algorithm_runtime.piece_input import external_group_key

from .dispatch.sgs_due_span import external_candidate_window


def rebuild_external_group_cache_from_seeds(
    *,
    seed_results: List[ScheduleResult],
    external_group_cache: Dict[Tuple[str, ...], Tuple[datetime, datetime]],
    warnings: List[str],
    fallback_counts: Dict[str, int],
    seed_group_keys: Dict[int, Tuple[str, ...]],
) -> None:
    """seed 注入时按组键把已排 merged 外协组成员的起止块写回 external_group_cache（audit 2026-07-20 A14）。

    背景：seed 注入原本只重建资源占用和批次进度，不重建外部组缓存；merged 组被部分种入时，
    未种成员 cache miss 会以推进后的批次进度为起点再消耗一次完整 ext_group_total_days，
    打破组内"同起止"合同且零留痕。
    触发面口径（第二核查修正）：健康冻结窗对 merged 组通常全进全出；真实触发偏
    部分种子、版本间工艺模板变化（如 separate→merged 漂移）或旧计划异常。
    合并外协种子在过滤待排工序前已生成精确组身份（seed_group_keys）；没有组身份的种子不归属合并组。
    同组 seed 成员起止不一致（重建不出一个组块）时降级留痕（warning + 计数）并不写缓存，
    未种成员按现状另起块——不静默。
    """
    if not seed_results:
        return

    blocks_by_group: Dict[Tuple[str, ...], List[Tuple[datetime, datetime]]] = {}
    for result in seed_results:
        key = seed_group_keys.get(result.op_id)
        if key is not None:
            blocks_by_group.setdefault(key, []).append((result.start_time, result.end_time))
    for key, blocks in blocks_by_group.items():
        distinct_blocks = sorted(set(blocks))
        if len(distinct_blocks) == 1:
            external_group_cache[key] = distinct_blocks[0]
            increment_counter(fallback_counts, "seed_external_group_cache_rebuilt_count")
            continue
        warnings.append(_inconsistent_group_block_warning(key, blocks=blocks, distinct_blocks=distinct_blocks))
        increment_counter(fallback_counts, "seed_external_group_block_inconsistent_count")


def _inconsistent_group_block_warning(
    key: Tuple[str, ...],
    *,
    blocks: List[Tuple[datetime, datetime]],
    distinct_blocks: List[Tuple[datetime, datetime]],
) -> str:
    bid, ext_group_id = key[:2]
    sample = "；".join(
        f"{start.strftime('%Y-%m-%d %H:%M')}~{end.strftime('%Y-%m-%d %H:%M')}" for start, end in distinct_blocks[:3]
    )
    return (
        f"沿用旧排产结果时发现外协合并组 {ext_group_id}（批次 {bid}）的已排成员起止不一致"
        f"（{len(blocks)} 条记录、{len(distinct_blocks)} 种起止，示例：{sample}），"
        f"无法恢复为一个组块；该组未沿用的成员将按当前批次进度另起新组块。"
    )


def schedule_external(
    *,
    calendar: Any,
    op: OpForScheduleAlgo,
    batch_progress: Dict[str, datetime],
    external_group_cache: Dict[Tuple[str, ...], Tuple[datetime, datetime]],
    base_time: datetime,
    end_dt_exclusive: Optional[datetime],
) -> Tuple[Optional[ScheduleResult], Optional[Dict[str, Any]]]:
    """排产外部工序：不占资源，只占用自然日周期。

    排产输入构建已把周期规范成正有限数：合并组读 ext_group_total_days，单道读 ext_days；这里直接使用。
    """
    bid = op.batch_id
    is_merged = op.ext_merge_mode == MERGED
    start, end = external_candidate_window(
        calendar, external_group_cache, op=op, prev_end=batch_progress.get(bid, base_time),
    )
    violation = bound_violation_code(start, end, end_dt_exclusive=end_dt_exclusive, finish_by=op.fixed_finish_by)
    if violation is not None:
        return None, {
            "code": violation,
            "source": EXTERNAL,
            "deadline": window_deadline_label(violation, end_dt_exclusive=end_dt_exclusive, finish_by=op.fixed_finish_by),
            "estimated_end_time": end.strftime("%Y-%m-%d %H:%M"),
            "ext_merge_mode": op.ext_merge_mode,
            "ext_group_id": op.ext_group_id,
        }
    # Only a group block that fits the window becomes the shared start/end of its members.
    if is_merged:
        external_group_cache.setdefault(external_group_key(op), (start, end))

    return _external_result(op, start, end), None


def _external_result(op: OpForScheduleAlgo, start: datetime, end: datetime) -> ScheduleResult:
    return ScheduleResult(
        op_id=op.id,
        op_code=op.op_code,
        batch_id=op.batch_id,
        seq=op.seq,
        machine_id=None,
        operator_id=None,
        start_time=start,
        end_time=end,
        source=EXTERNAL,
        op_type_name=op.op_type_name,
    )
