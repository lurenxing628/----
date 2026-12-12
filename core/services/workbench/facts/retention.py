"""一条安排的保留原因（``RetentionReason``）的唯一判定：候选生成、候选采用复核与试调采用共用。"""

from enum import Enum

from core.models.enums import RetentionReason, ScheduleBasisKind


class RetentionSource(str, Enum):
    """种子准备为每道工序定型的保留来源（不含执行种子与合并外协派生，后两者由区间来源 ``ScheduleBasisKind`` 唯一决定）。"""

    NONE = "none"
    WIP_CONTINUATION = "wip_continuation"
    BATCH_PINNED = "batch_pinned"
    HOLD_WINDOW = "hold_window"
    BASELINE_FILL = "baseline_fill"


_RETENTION_BY_SOURCE = {
    RetentionSource.NONE: RetentionReason.NONE.value,
    RetentionSource.WIP_CONTINUATION: RetentionReason.WIP_CONTINUATION.value,
    RetentionSource.BATCH_PINNED: RetentionReason.BATCH_PINNED.value,
    RetentionSource.HOLD_WINDOW: RetentionReason.HOLD_WINDOW.value,
    RetentionSource.BASELINE_FILL: RetentionReason.BASELINE_FILL.value,
}


def retention_reason(basis_kind: str, *, retention_source: RetentionSource) -> str:
    """``basis_kind`` 是这道工序采用后的区间来源；``retention_source`` 是种子准备给它定型的保留来源。

    优先级：执行种子 ``report_protected`` > 合并外协派生 ``group_derived`` > 续占 ``wip_continuation``
    > 钉死 ``batch_pinned`` > 不重排时段 ``hold_window`` > 底盘保留 ``baseline_fill`` > ``none``。
    """
    if basis_kind == ScheduleBasisKind.EXECUTION_SEED.value:
        return RetentionReason.REPORT_PROTECTED.value
    if basis_kind == ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value:
        return RetentionReason.GROUP_DERIVED.value
    return _RETENTION_BY_SOURCE[retention_source]
