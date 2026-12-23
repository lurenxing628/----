"""一次求解保存的共同优化过程 v2：Go 终帧的过程标量、各方向的配额、阶段与在任最优变化点，以及点所指的评分范围。

过程点评分与候选各方向评分走同一个换算（``objective.score_display_values``）；评分范围按 ``SolveOutcome.scopes`` 的下标
编成 ``"1"``、``"2"``…，范围成员在这里仍是工序编号与批次号，结果准备换成永久编号（``result_preparation``）。
"""

from typing import Any, Dict

from core.models.objective import OBJECTIVE_SPECS, score_display_values
from core.models.workbench_run_artifact import UNIFIED_PROCESS_VERSION

from .solve_outcome_types import SolveDirection, SolveOutcome


def _scope_ref(index: int) -> str:
    return str(index + 1)


def _target(direction: SolveDirection) -> Dict[str, Any]:
    order = ["failed_ops", *OBJECTIVE_SPECS[direction.objective].metric_keys]
    return {
        "objective_status": direction.status,
        "allotted_decodes": direction.allotted_decodes,
        "consumed_decodes": direction.consumed_decodes,
        "first_improvement_seq": direction.first_improvement_seq,
        "last_improvement_seq": direction.last_improvement_seq,
        "winner_reason_code": direction.winner_reason_code,
        "event_total_count": direction.event_total_count,
        "field_order": order,
        "stages": [
            {
                "phase": span.phase,
                "first_seq": span.first_seq,
                "last_seq": span.last_seq,
                "decodes": span.decodes,
                "improvements": span.improvements,
            }
            for span in direction.stages
        ],
        "points": [
            {
                "seq": point.seq,
                "phase": point.phase,
                "search_objective": point.search_objective,
                "scope_ref": _scope_ref(point.scope_index),
                "flags": list(point.flags),
                "score": score_display_values(order, point.score),
            }
            for point in direction.points
        ],
    }


def saved_process(outcome: SolveOutcome, config) -> Dict[str, Any]:
    """``outcome`` 在运行配置 ``config`` 下保存的共同优化过程（契约第 6 节；范围成员待结果准备换成永久编号）。"""
    return {
        "version": UNIFIED_PROCESS_VERSION,
        "primary_objective": config.objective,
        "target_objectives": [direction.objective for direction in outcome.directions],
        "search_depth_tier": config.search_depth_tier,
        "elapsed_ms": outcome.elapsed_us // 1000,
        "stop_reason": outcome.stop_reason,
        "budget_decodes": outcome.budget_decodes,
        "consumed_decodes": outcome.consumed_decodes,
        "reused_decodes": outcome.reused_decodes,
        "first_complete_seq": outcome.first_complete_seq,
        "targets": {direction.objective: _target(direction) for direction in outcome.directions},
        "scopes": {
            _scope_ref(index): {
                "objective_scope": scope.objective_scope,
                "components_known": scope.components_known,
                "is_complete": scope.is_complete,
                "scheduled_operation_ids": scope.op_ids,
                "complete_batch_ids": scope.batch_ids,
            }
            for index, scope in enumerate(outcome.scopes)
        },
    }
