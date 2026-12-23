"""策略卡的宿主业务准备：在共享硬底业务准备上按本卡保留的底盘原安排派生种子与保留来源。

排产计算按每张有效卡的底盘保留派生，候选采用复核按已存候选的底盘保留重建，两处都用这里的同一份派生；本卡的工时账由
出卡后的工时账一次给出（``input_effort.ResultEfforts``）。
"""

from dataclasses import replace
from typing import Any, Dict, FrozenSet, List, Mapping, Sequence

from core.services.workbench.facts.retention import RetentionSource
from core.services.workbench.run.baseline_retention_seeds import (
    BASELINE_FILL_SEED_SOURCE,
    materialize_baseline_retention_seeds,
)


def prepare_baseline_fill_seeds(
    business,
    baseline_fill_op_ids: FrozenSet[int],
    *,
    plan_rows: Mapping[int, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """把底盘保留工序集合一次物化为种子（底盘原安排照抄正式计划行）。"""
    return materialize_baseline_retention_seeds(
        baseline_fill_op_ids,
        plan_rows=plan_rows,
        op_by_id={op.id: op for op in business.operations},
        seed_source=BASELINE_FILL_SEED_SOURCE,
    )


def derive_card_business_input(business, *, baseline_fill_seeds: Sequence[Dict[str, Any]]):
    """在共享硬底 ``business`` 上派生单张策略卡的种子准备（不重做业务准备、不重复物化种子）；``baseline_fill_seeds``
    非空（空集合的卡就是硬底本身）。"""
    bf_op_ids = frozenset(seed["op_id"] for seed in baseline_fill_seeds)
    card_seeds = replace(
        business.seeds,
        seed_results=sorted([*business.seeds.seed_results, *baseline_fill_seeds], key=lambda seed: seed["op_id"]),
        to_schedule=[op for op in business.seeds.to_schedule if op.id not in bf_op_ids],
        retention_source_by_op_id={
            oid: (RetentionSource.BASELINE_FILL if oid in bf_op_ids else src)
            for oid, src in business.seeds.retention_source_by_op_id.items()
        },
    )
    return replace(business, seeds=card_seeds)
