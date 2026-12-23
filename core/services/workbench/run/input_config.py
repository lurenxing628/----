"""A validated one-run configuration copy with no bootstrap or write service."""

from dataclasses import replace

from core.models.objective import OBJECTIVE_SPECS


def run_options(settings, snapshot):
    """Fix this admission's actual search depth tier and shared search directions once."""
    primary = snapshot.objective
    tier = settings.get("search_depth_tier", snapshot.search_depth_tier)
    return {
        "primary_objective": primary,
        "target_objectives": list(OBJECTIVE_SPECS[primary].target_objectives),
        "search_depth_tier": tier,
        "algo_mode": snapshot.algo_mode,
        "graph_analysis_mode": snapshot.graph_analysis_mode,
    }


def candidate_config(settings, *, snapshot):
    # 工作台不按配置里的冻结开关和天数推算窗口：不重排时段由 core.models.workbench_preflight 定好后显式交给冻结逻辑。
    return replace(
        snapshot,
        search_depth_tier=settings.get("search_depth_tier", snapshot.search_depth_tier),
        auto_assign_enabled=settings["missing_resource_policy"] == "auto_assign",
        freeze_window_enabled=False,
        freeze_window_days=0,
    )
