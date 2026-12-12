"""Prepare final identities, serialization and decision projections in the compute snapshot."""

from core.algorithm_contracts.operation_effort import RUNTIME_REQUIREMENT_BASIS
from core.models.workbench_run_compute import PreparedRunResult
from core.models.workbench_run_job import durable_value
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.scheduler.run.optimizer.shared_process import numeric_score
from core.services.scheduler.run.schedule_candidate_plan import BUSINESS_FIELDS
from core.services.workbench.facts.candidate_artifact import (
    PLAN_FIELDS,
    evaluation_record,
    metrics_record,
    result_traces,
    scoring_scope_record,
    summary_record,
    validated_payload_record,
)
from core.services.workbench.facts.candidate_projection import unplanned_reason_summary
from core.services.workbench.facts.decision_read_model import build_decision_read_models
from core.services.workbench.facts.retention import retention_reason
from core.services.workbench.history_entries.writer import prepare_run_entry_digests
from core.shared.refs import new_ref
from data.repositories.workbench_run_repo import encode_decision_read_models, encode_result
from data.repositories.workbench_run_result_repo import encode_candidate_rows

from .preflight_capacity import diagnose_skipped_window_hard_reasons


def _candidate_tasks(payload, identities, computation, *, candidate_key):
    """The candidate's arrangements as the typed rows ``CandidateStore.tasks`` reads back; times stay datetimes.

    Each row's retention reason follows that card's admission: its interval basis (``basis_kind_by_op_id``) and its
    typed retention source (``seeds.retention_source_by_op_id``), by the one rule adoption re-checks
    (``facts/retention``)."""
    business = computation.candidate_inputs[candidate_key]
    retention_sources = business.seeds.retention_source_by_op_id
    basis = business.basis_kind_by_op_id
    tasks = []
    for row in payload.schedule_rows:
        if row.op_id not in identities:
            raise ValueError("Candidate operation identity is missing")
        tasks.append({"row_ref": new_ref(), "operation_ref": identities[row.op_id], "op_id": row.op_id,
                      "source": row.source, "machine_id": row.machine_id, "operator_id": row.operator_id,
                      "start_time": row.start_time, "end_time": row.end_time,
                      "retention_reason": retention_reason(
                          basis[row.op_id], retention_source=retention_sources[row.op_id]
                      )})
    return tasks


def _business_record(candidate, run_ref):
    """The plan's BUSINESS_FIELDS as the artifact and the receipt summary both store them: each evaluation as its
    stored record, and the search evidence names this run."""
    record = {name: durable_value(getattr(candidate, name)) for name in BUSINESS_FIELDS}
    record["evaluations"] = {target: evaluation_record(evaluation) for target, evaluation in record["evaluations"].items()}
    record["search_evidence_ref"] = {**record["search_evidence_ref"], "run_ref": run_ref}
    return record


def _candidate_artifact(candidate, payload, *, target_objectives, business_record):
    """The stored artifact, built from the facts/candidate_artifact key table; task rows own the arrangement."""
    artifact = {name: durable_value(getattr(candidate, name)) for name in PLAN_FIELDS}
    artifact.update(business_record)
    scope = candidate.evaluations[candidate.objective_name]["scoring_scope"]
    artifact.update(
        sort_strategy=candidate.used_strategy.value,
        score=numeric_score(candidate.score, components_known=scope["components_known"]),
        target_objectives=list(target_objectives),
        summary=summary_record(candidate.summary),
        metrics=metrics_record(candidate.metrics),
        results=result_traces(candidate.results),
        validated_payload=validated_payload_record(payload),
    )
    return artifact


def _prepare_candidate(candidate, computation, identities, *, business_record):
    payload = computation.candidate_outcomes[candidate.candidate_key].validated_payload
    artifact = _candidate_artifact(candidate, payload, business_record=business_record,
                                   target_objectives=computation.candidate_comparison.target_objectives)
    return {"candidate_ref": new_ref(), "key": candidate.candidate_key, "sequence": candidate.sequence,
            "strategy_role": candidate.strategy_role, "label": candidate.label, "artifact": artifact,
            "tasks": _candidate_tasks(payload, identities, computation, candidate_key=candidate.candidate_key)}


def _prepare_result_artifacts(computation, identities, *, run_ref, batch_refs):
    comparison = computation.candidate_comparison
    business_records = [_business_record(candidate, run_ref) for candidate in comparison.candidates]
    candidates = [_prepare_candidate(candidate, computation, identities, business_record=record)
                  for candidate, record in zip(comparison.candidates, business_records)]
    selected = comparison.selection.selected_candidate_key
    selection = _selection_references(comparison.selection, candidates)
    summary = durable_value(computation.result_summary_obj)
    process = comparison.unified_process
    comparison_summary = summary["algo"]["candidate_comparison"]
    comparison_summary["selection"] = selection
    for candidate_summary, record in zip(comparison_summary["candidates"], business_records):
        candidate_summary.update(record)
    by_candidate, items_by_input = {}, {}
    for row in candidates:
        card_input = computation.candidate_inputs[row["key"]]
        input_key = id(card_input)
        if input_key not in items_by_input:
            items, seen = [], set()
            for effort in card_input.operation_efforts:
                if effort.op_id not in identities or effort.op_id in seen:
                    raise ValueError("Runtime effort operation identity is missing or duplicated")
                seen.add(effort.op_id)
                items.append({**durable_value(effort.to_dict()), "operation_ref": identities[effort.op_id]})
            items_by_input[input_key] = items
        by_candidate[row["candidate_ref"]] = items_by_input[input_key]
    receipt_candidates = [
        {
            "candidate_ref": row["candidate_ref"],
            "label": row["label"],
            "strategy_role": row["strategy_role"],
            "task_count": len(row["tasks"]),
            "selected": row["key"] == selected,
        }
        for row in candidates
    ]
    receipt = PersistedReceipt(
        state=computation.state,
        candidates=receipt_candidates,
        selection=selection,
        summary=summary,
        operation_effort={"effort_basis": RUNTIME_REQUIREMENT_BASIS, "by_candidate": by_candidate},
        candidates_by_ref={row["candidate_ref"]: row for row in receipt_candidates},
    )
    saved_process = {**process, "scopes": {key: _scope_references(scope, identities, batch_refs)
                                           for key, scope in process["scopes"].items()}}
    return candidates, receipt, saved_process


def _selection_references(selection, candidates):
    """Map engine keys once, beside the candidate identities allocated in this transaction."""
    refs = {row["key"]: row["candidate_ref"] for row in candidates}
    value = durable_value(selection.to_dict())
    key = value.pop("selected_candidate_key")
    value["selected_candidate_ref"] = refs[key]
    value["objective_winners"] = {target: refs[winner] if winner is not None else None
                                 for target, winner in value["objective_winners"].items()}
    scope = value["scoring_scope"]
    value["scoring_scope"] = scoring_scope_record(scope, scheduled=scope["scheduled_operation_ids"],
                                                  complete=scope["complete_batch_ids"])
    strategy_cards = value["strategy_cards"]
    if strategy_cards is not None:
        mapped_cards = dict(strategy_cards)
        winner_key = mapped_cards.pop("objective_winner_candidate_key")
        mapped_cards["objective_winner_candidate_ref"] = refs[winner_key] if winner_key is not None else None
        default_cmp = dict(mapped_cards["default_comparison"])
        ref_key = default_cmp.pop("reference_candidate_key")
        default_cmp["reference_candidate_ref"] = refs[ref_key] if ref_key is not None else None
        mapped_cards["default_comparison"] = default_cmp
        value["strategy_cards"] = mapped_cards
    return value


def _scope_references(scope, identities, batch_refs):
    return {**{key: value for key, value in scope.items()
               if key not in ("scheduled_operation_ids", "complete_batch_ids")},
            "scheduled_operation_refs": [identities[op_id] for op_id in scope["scheduled_operation_ids"]],
            "complete_batch_refs": [batch_refs[batch_id] for batch_id in scope["complete_batch_ids"]]}


def prepare_run_result(computation, *, run, capture, admission, facts, disposition):
    """Build the final bundle once before the parent completion transaction; operation ids name their permanent refs
    through the run's admitted generation facts (``GenerationFacts.operation_refs``)."""
    batch_refs = {key: ref for (kind, key), ref in facts.entity_refs.items() if kind == "batch"}
    candidates, receipt, process = _prepare_result_artifacts(computation, facts.operation_refs, run_ref=run["run_ref"],
                                                             batch_refs=batch_refs)
    packets = {}
    hard_reasons_by_input = {}
    for candidate in candidates:
        candidate.update(run_ref=run["run_ref"], task_count=len(candidate["tasks"]))
        outcome = computation.candidate_outcomes[candidate["key"]]
        payload = outcome.validated_payload
        card_input = computation.candidate_inputs[candidate["key"]]
        has_unscheduled = any(
            row["op_id"] not in payload.scheduled_op_ids and row["op_id"] not in card_input.closed_out_op_ids
            for row in card_input.dispositions
        )
        if not has_unscheduled:
            unplanned_summary = {"has_window_truncation": False, "items": []}
        else:
            input_key = id(card_input)
            if input_key not in hard_reasons_by_input:
                hard_reasons_by_input[input_key] = diagnose_skipped_window_hard_reasons(
                    settings=card_input.settings,
                    facts=card_input.facts,
                    batches=card_input.batches,
                    operations=card_input.operations,
                    dispositions=card_input.dispositions,
                    topology=card_input.topology,
                    seed_results=card_input.seeds.seed_results,
                    unproven_machines=card_input.execution_guard.unproven_machine_ids,
                    unproven_operators=card_input.execution_guard.unproven_operator_ids,
                    start=card_input.start,
                    end_date=card_input.end_date,
                    fixed_bounds=card_input.fixed_bounds,
                )
            unplanned_summary = unplanned_reason_summary(
                candidate["artifact"],
                disposition,
                missing_resource_policy=card_input.settings["missing_resource_policy"],
                scheduled_op_ids=payload.scheduled_op_ids,
                closed_out_op_ids=card_input.closed_out_op_ids,
                hard_reason_by_op=hard_reasons_by_input[input_key],
                group_by_op_id=card_input.topology.group_by_op_id,
            )
        intervals = {task["row_ref"]: (task["start_time"], task["end_time"]) for task in candidate["tasks"]}
        packets[candidate["candidate_ref"]] = {
            "raw_tasks": candidate["tasks"],
            "intervals": intervals,
            "scheduled_op_ids": payload.scheduled_op_ids,
            "unplanned_reason_summary": unplanned_summary,
        }
    models = build_decision_read_models(
        run, capture, receipt, candidates, packets,
        facts=facts, admission=admission, process=process, disposition=disposition,
        original_infeasible_batch_refs=computation.original_infeasible_batch_refs,
    )
    selected_ref = receipt.selection["selected_candidate_ref"]
    selected_cand = next(row for row in candidates if row["candidate_ref"] == selected_ref)
    entry_digests = prepare_run_entry_digests(
        run["run_ref"], capture, facts, receipt, selected_cand, selected_cand["tasks"]
    )
    return PreparedRunResult(encode_candidate_rows(candidates), encode_result(receipt.document()), receipt,
                             encode_decision_read_models(models), entry_digests)
