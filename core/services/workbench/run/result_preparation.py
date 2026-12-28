"""在计算快照外、写事务之前一次准备好排产结果：候选身份、序列化、决策读模型与影响账单；回执随终态时刻一起编码
（``terminal.prepare_run_terminal``），写事务内只插入。"""

from dataclasses import replace
from typing import Any, Dict, Tuple

from core.models.enums import OperationEffortBasis, RunCandidateStrategyRole
from core.models.scheduler_public_errors import summarize_unscheduled_reasons
from core.models.workbench_run_compute import PreparedRunResult
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.workbench.facts.decision_read_model import build_decision_read_models
from core.services.workbench.facts.retention import retention_reason
from core.services.workbench.facts.run_impacts import RunOperationChanges, build_published_run_impact_rows
from core.shared.refs import new_ref
from data.repositories.workbench_plan_impacts_repo import encode_impact_rows
from data.repositories.workbench_run_repo import encode_decision_read_models
from data.repositories.workbench_run_result_repo import encode_candidate_rows

from .preflight_capacity import diagnose_skipped_window_hard_reasons

_RUSH = RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value


def _candidate_tasks(candidate, identities):
    """The candidate's arrangements as the typed rows ``CandidateStore.tasks`` reads back; times stay datetimes.

    Each row's retention reason follows that card's admission: its interval basis (``basis_kind_by_op_id``) and its
    typed retention source (``seeds.retention_source_by_op_id``), by the one rule adoption re-checks
    (``facts/retention``)."""
    business = candidate.business
    retention_sources = business.seeds.retention_source_by_op_id
    basis = business.basis_kind_by_op_id
    tasks = []
    for row in candidate.payload.schedule_rows:
        if row.op_id not in identities:
            raise ValueError("Candidate operation identity is missing")
        tasks.append(
            {
                "row_ref": new_ref(),
                "operation_ref": identities[row.op_id],
                "op_id": row.op_id,
                "source": row.source,
                "machine_id": row.machine_id,
                "operator_id": row.operator_id,
                "start_time": row.start_time,
                "end_time": row.end_time,
                "retention_reason": retention_reason(basis[row.op_id], retention_source=retention_sources[row.op_id]),
            }
        )
    return tasks


def _prepare_candidate(candidate, identities):
    return {
        "candidate_ref": new_ref(),
        "key": candidate.key,
        "sequence": candidate.sequence,
        "strategy_role": candidate.strategy_role,
        "label": candidate.label,
        "artifact": candidate.artifact,
        "tasks": _candidate_tasks(candidate, identities),
    }


def _operation_effort(computation, rows, identities):
    """Each candidate's runtime effort items by candidate ref; cards sharing one effort ledger share one list, and an
    effort several ledgers share (``ResultEfforts.for_fills`` keeps every unreplaced hard-floor item) is serialized
    once into one read-only item."""
    by_candidate, items_by_input = {}, {}
    item_by_effort: Dict[int, Dict[str, Any]] = {}
    for candidate, row in zip(computation.candidates, rows):
        input_key = id(candidate.operation_efforts)
        if input_key not in items_by_input:
            items, seen = [], set()
            for effort in candidate.operation_efforts:
                if effort.op_id not in identities or effort.op_id in seen:
                    raise ValueError("Runtime effort operation identity is missing or duplicated")
                seen.add(effort.op_id)
                item = item_by_effort.get(id(effort))
                if item is None:
                    item = item_by_effort[id(effort)] = {**effort.to_dict(), "operation_ref": identities[effort.op_id]}
                items.append(item)
            items_by_input[input_key] = items
        by_candidate[row["candidate_ref"]] = items_by_input[input_key]
    return {"effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value, "by_candidate": by_candidate}


def _prepare_result_artifacts(computation, identities, *, batch_refs):
    rows = [_prepare_candidate(candidate, identities) for candidate in computation.candidates]
    selection = _selection_references(computation.selection, rows)
    receipt_candidates = [
        {
            "candidate_ref": row["candidate_ref"],
            "label": row["label"],
            "strategy_role": row["strategy_role"],
            "task_count": len(row["tasks"]),
            "selected": row["candidate_ref"] == selection["selected_candidate_ref"],
        }
        for row in rows
    ]
    receipt = PersistedReceipt(
        state=computation.state,
        candidates=receipt_candidates,
        selection=selection,
        operation_effort=_operation_effort(computation, rows, identities),
        candidates_by_ref={row["candidate_ref"]: row for row in receipt_candidates},
    )
    process = computation.process
    saved_process = {
        **process,
        "scopes": {key: _scope_references(scope, identities, batch_refs) for key, scope in process["scopes"].items()},
    }
    return rows, receipt, saved_process


def _ref(refs, key):
    return None if key is None else refs[key]


def _selection_references(selection, rows):
    """Map candidate keys once, beside the candidate identities allocated for this result."""
    refs = {row["key"]: row["candidate_ref"] for row in rows}
    value = {name: item for name, item in selection.items() if name != "selected_candidate_key"}
    value["selected_candidate_ref"] = refs[selection["selected_candidate_key"]]
    value["objective_winners"] = {
        target: _ref(refs, winner) for target, winner in selection["objective_winners"].items()
    }
    cards = selection["strategy_cards"]
    if cards is not None:
        comparison = cards["default_comparison"]
        value["strategy_cards"] = {
            **cards,
            "default_comparison": {
                "comparison_mode": comparison["comparison_mode"],
                "reference_candidate_ref": _ref(refs, comparison["reference_candidate_key"]),
            },
        }
    return value


def _scope_references(scope, identities, batch_refs):
    return {
        **{key: value for key, value in scope.items() if key not in ("scheduled_operation_ids", "complete_batch_ids")},
        "scheduled_operation_refs": [identities[op_id] for op_id in scope["scheduled_operation_ids"]],
        "complete_batch_refs": [batch_refs[batch_id] for batch_id in scope["complete_batch_ids"]],
    }


def _with_rush_machine_changes(receipt, changes):
    """B 卡换设备工序数与影响账单同源：正式计划到 B 卡候选各批次换设备工序数之和（``RunOperationChanges``，影响账单
    复用同一份批次摘要）；B 卡不可用时为 0。没有底盘时没有策略卡，回执原样。"""
    cards = receipt.selection["strategy_cards"]
    if cards is None:
        return receipt
    rush = cards[_RUSH]
    roles = {row["strategy_role"]: row["candidate_ref"] for row in receipt.candidates}
    count = (
        sum(summary.machine_change_count for summary in changes.batch_summaries("official", roles[_RUSH]).values())
        if rush["available"]
        else 0
    )
    selection = {**receipt.selection, "strategy_cards": {**cards, _RUSH: {**rush, "machine_change_count": count}}}
    return replace(receipt, selection=selection)


def prepare_run_result(computation, *, run, capture, admission, facts, disposition):
    """Build the final bundle once before the parent completion transaction; operation ids name their permanent refs
    through the run's admitted generation facts (``GenerationFacts.operation_refs``)."""
    batch_refs = {key: ref for (kind, key), ref in facts.entity_refs.items() if kind == "batch"}
    candidates, receipt, process = _prepare_result_artifacts(computation, facts.operation_refs, batch_refs=batch_refs)
    packets = {}
    hard_reasons_by_input = {}
    unplanned_by_key: Dict[Tuple[int, int], Dict[str, Any]] = {}
    canonical_by_payload: Dict[int, str] = {}
    canonical_by_side: Dict[str, str] = {}
    for computed, candidate in zip(computation.candidates, candidates):
        cand_ref = candidate["candidate_ref"]
        candidate.update(run_ref=run["run_ref"], task_count=len(candidate["tasks"]))
        payload, card_input = computed.payload, computed.business
        canonical_ref = canonical_by_payload.setdefault(id(payload), cand_ref)
        canonical_by_side[cand_ref] = canonical_ref
        summary_key = (id(card_input), id(payload))
        if summary_key not in unplanned_by_key:
            has_unscheduled = any(
                row["op_id"] not in payload.scheduled_op_ids and row["op_id"] not in card_input.closed_out_op_ids
                for row in card_input.dispositions
            )
            if not has_unscheduled:
                unplanned_by_key[summary_key] = {"has_window_truncation": False, "items": []}
            else:
                input_key = id(card_input)
                if input_key not in hard_reasons_by_input:
                    hard_reasons_by_input[input_key] = diagnose_skipped_window_hard_reasons(card_input)
                unplanned_by_key[summary_key] = summarize_unscheduled_reasons(
                    candidate["artifact"]["summary"]["failure_details"],
                    disposition.values(),
                    missing_resource_policy=card_input.settings["missing_resource_policy"],
                    scheduled_op_ids=payload.scheduled_op_ids,
                    closed_out_op_ids=card_input.closed_out_op_ids,
                    hard_reason_by_op=hard_reasons_by_input[input_key],
                    group_by_op_id=card_input.topology.group_by_op_id,
                )
        unplanned_summary = unplanned_by_key[summary_key]
        intervals = {task["row_ref"]: (task["start_time"], task["end_time"]) for task in candidate["tasks"]}
        packets[cand_ref] = {
            "raw_tasks": candidate["tasks"],
            "intervals": intervals,
            "scheduled_op_ids": payload.scheduled_op_ids,
            "unplanned_reason_summary": unplanned_summary,
            "canonical_ref": canonical_ref,
        }
    models = build_decision_read_models(
        run,
        capture,
        receipt,
        candidates,
        packets,
        facts=facts,
        admission=admission,
        process=process,
        disposition=disposition,
        original_infeasible_batch_refs=computation.original_infeasible_batch_refs,
    )
    changes = RunOperationChanges(
        models["operation_catalog"], models["side_operations"], canonical_by_side=canonical_by_side
    )
    # 换设备工序数要等读模型算出各侧工序才有：先回填回执与表头的选择结果，再一次编码。
    receipt = _with_rush_machine_changes(receipt, changes)
    models["run_model"]["header"]["selection"] = receipt.selection
    encoded_impacts = tuple(
        encode_impact_rows(build_published_run_impact_rows(models["impact_context"], changes=changes))
    )
    return PreparedRunResult(
        encode_candidate_rows(candidates),
        receipt,
        encode_decision_read_models(run["run_ref"], admission, models),
        encoded_impacts,
    )
