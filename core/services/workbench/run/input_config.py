"""A validated one-run configuration copy with no bootstrap or write service."""

from dataclasses import replace

from core.models.objective import normalize_objective_name, target_objectives_for


def run_options(settings, snapshot):
    """Fix this admission's actual budget and shared search directions once."""
    primary = normalize_objective_name(snapshot.objective)
    budget = settings.get("time_budget_seconds", snapshot.time_budget_seconds)
    return {"primary_objective": primary,
            "target_objectives": list(target_objectives_for(primary)), "time_budget_seconds": budget,
            "algo_mode": snapshot.algo_mode, "graph_analysis_mode": snapshot.graph_analysis_mode}


def candidate_config(settings, *, snapshot):
    # 工作台不按配置里的冻结开关和天数推算窗口：不重排时段由 core.models.workbench_preflight 定好后显式交给冻结逻辑。
    return replace(
        snapshot, time_budget_seconds=settings.get("time_budget_seconds", snapshot.time_budget_seconds),
        auto_assign_enabled=settings["missing_resource_policy"] == "auto_assign",
        freeze_window_enabled=False,
        freeze_window_days=0,
    )
