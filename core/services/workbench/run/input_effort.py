"""Bind retained requirements to their last official saved calculation source."""

from core.services.scheduler.run.operation_effort import build_operation_efforts


def _missing(message):
    return {
        "data_gaps": [
            {
                "field": "saved_runtime_requirement",
                "code": "runtime_requirement_source_missing",
                "message": message,
            }
        ]
    }


def saved_seed_efforts(facts, seed_results, execution_facts, *, closed_out_op_ids):
    """Read original run/trial work once per actual official version, without math."""
    op_ids = list(
        dict.fromkeys(
            [
                *(seed["op_id"] for seed in seed_results if seed["seed_source"] != "wip_continuation"),
                *sorted(closed_out_op_ids),
            ]
        )
    )
    if not op_ids:
        return {}
    result, sources = {}, {}
    for op_id in op_ids:
        fact = execution_facts.get(op_id)
        version = fact.schedule_version if fact is not None else None
        if version not in sources:
            if type(version) is not int:
                sources[version] = None
            else:
                context = facts.official_source(version)
                sources[version] = context["documents"].operation_effort if context is not None else None
        source = sources[version]
        ref = facts.operation_refs.get(op_id)
        item = source.get(ref) if source is not None else None
        if item is not None:
            result[op_id] = item
        else:
            result[op_id] = _missing("原样保留安排的实际需求账缺失；保留原安排，准备和加工分解列为缺项。")
    return result


def prepare_operation_efforts(
    *, facts, operations, batches, algo_ops, seeds, execution_facts, projections, closed_out_op_ids,
):
    slot_quantities = {
        op_id: fact.slot_quantity
        for op_id, fact in execution_facts.items()
        if fact.disposition_kind == "paused" and fact.slot_quantity is not None
    }
    return build_operation_efforts(
        operations=operations,
        batches=batches,
        algo_operations=algo_ops,
        operations_to_schedule=seeds.to_schedule,
        retention_source_by_op_id=seeds.retention_source_by_op_id,
        execution_projections={op.id: projections[facts.operation_refs[op.id]] for op in operations},
        saved_efforts=saved_seed_efforts(
            facts, seeds.seed_results, execution_facts, closed_out_op_ids=closed_out_op_ids
        ),
        slot_quantities=slot_quantities,
    )
