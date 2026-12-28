"""排产优化目标探索方向与评分指标顺序常量（与 Go internal/wire.ObjectiveSpecOf 同源）。

由 solver_go/cmd/wiregen 按唯一一张协议表生成，不要手改；改目标规格改 wiregen，在 solver_go 目录运行
``go run ./cmd/wiregen`` 重新生成，``go run ./cmd/wiregen --check`` 核对生成物与协议表一致。
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping, Tuple

SOLVE_OBJECTIVE_TARGETS: Mapping[str, Tuple[str, ...]] = MappingProxyType(
    {
        "min_overdue": ("min_overdue", "min_tardiness", "min_changeover"),
        "min_tardiness": ("min_tardiness", "min_overdue", "min_changeover"),
        "min_weighted_tardiness": ("min_weighted_tardiness", "min_overdue", "min_changeover"),
        "min_changeover": ("min_changeover", "min_overdue", "min_tardiness"),
    }
)

SOLVE_OBJECTIVE_METRICS: Mapping[str, Tuple[str, ...]] = MappingProxyType(
    {
        "min_overdue": (
            "overdue_count",
            "weighted_tardiness_hours",
            "total_tardiness_hours",
            "makespan_hours",
            "changeover_count",
        ),
        "min_tardiness": (
            "total_tardiness_hours",
            "overdue_count",
            "weighted_tardiness_hours",
            "makespan_hours",
            "changeover_count",
        ),
        "min_weighted_tardiness": (
            "weighted_tardiness_hours",
            "total_tardiness_hours",
            "makespan_hours",
            "changeover_count",
        ),
        "min_changeover": (
            "changeover_count",
            "overdue_count",
            "total_tardiness_hours",
            "weighted_tardiness_hours",
            "makespan_hours",
        ),
    }
)

__all__ = ["SOLVE_OBJECTIVE_METRICS", "SOLVE_OBJECTIVE_TARGETS"]
