"""Lazy batch membership and remaining requirements for one candidate anchor."""

from dataclasses import dataclass
from typing import Any, Dict, List

from core.models.workbench_run_candidate import reject
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.preparation_projection import preparation_metrics, public_preparation_metrics
from core.shared.pagination import page_dict

from .decision_completion import compact_completion
from .decision_session import DecisionLoad, decision_snapshot_scope, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery
from .decision_tradeoffs import detail_drill

COMPLETION_FILTERS = {
    "all": None,
    "complete": "complete_batch_refs",
    "closed_out": "closed_out_batch_refs",
    "unfinished": "incomplete_batch_refs",
    "ordinary": "ordinary_incomplete_batch_refs",
    "deferred": "deferred_batch_refs",
    "unknown": "unknown_batch_refs",
}


def normalize_completion_filters(*, completion_filter="all", sort="batch_id", order="asc"):
    if completion_filter not in COMPLETION_FILTERS or sort != "batch_id" or order not in ("asc", "desc"):
        reject("invalid_input", "工序安排的筛选类别或排序条件无效，请重新选择。", 422)
    return {"section": "completion-batches", "completion_filter": completion_filter, "sort": sort, "order": order}


def _remaining_drill(source, key, has_remaining: bool, *, batch_ref=None):
    if not has_remaining:
        return None
    query = {"work_scope": "remaining"}
    if batch_ref is not None:
        query["batch_ref"] = batch_ref
    return detail_drill(source, key, "preparation", query)


def _batch_row(source, key, item, remaining, empty_metrics):
    """One listed batch: ``remaining`` is its entry among the scope's remaining batches, None for a batch with nothing
    left to arrange, whose public metrics are the page's one empty summary (``empty_metrics``)."""
    if remaining is None:
        count = unplanned_count = deferred_count = 0
        metrics = empty_metrics
    else:
        count = remaining["operation_count"]
        unplanned_count = len(remaining["unplanned_operation_refs"])
        deferred_count = len(remaining["deferred_operation_refs"])
        metrics = public_preparation_metrics(remaining["metrics"])
    return {
        "batch_ref": item["batch_ref"],
        "batch_label": item["batch_id"],
        "part_no": item["part_no"],
        "part_label": item["part_label"],
        "quantity": item["quantity"],
        "completion_state": item["completion_state"],
        "schedule_complete": item["schedule_complete"],
        "delivery_source": item["delivery_source"],
        "scheduled_operation_count": item["scheduled_operation_count"],
        "unplanned_operation_count": unplanned_count,
        "deferred_operation_count": deferred_count,
        "remaining_work": {"operation_count": count, "metrics": metrics},
        "issues": item["issues"],
        "remaining_drill": _remaining_drill(source, key, count > 0, batch_ref=item["batch_ref"]),
    }


@dataclass(frozen=True)
class CompletionPage:
    """One page of the selected candidate's saved batch deliveries in the completion filter, read in the snapshot."""

    page: int
    size: int
    deliveries: List[Dict[str, Any]]
    total: int


def read_completion_page(source, filters, *, page: int = 1, size: int = 20) -> CompletionPage:
    key = source.selected_ref
    if key is None:
        reject("invalid_input", "请选择本次排产中的候选后查看工序安排。", 422)
    scope = source.completion.scope(key)
    membership = COMPLETION_FILTERS[filters["completion_filter"]]
    deliveries, total = source.paged_completion_deliveries(
        key,
        batch_refs=None if membership is None else scope[membership],
        order=filters["order"],
        offset=(page - 1) * size,
        limit=size,
    )
    return CompletionPage(page, size, deliveries, total)


def completion_batches(source, filters, completion_page: CompletionPage):
    key, candidate = source.selected_ref, source.selected
    scope = source.completion.scope(key)
    page, size, total = completion_page.page, completion_page.size, completion_page.total
    offset = (page - 1) * size
    selected = completion_page.deliveries
    has_remaining = bool(scope["unplanned_operation_refs"] or scope["deferred_operation_refs"])
    remaining = source.completion.remaining_batches(key)
    # 页内没有剩余工序的批次（已排齐、已结案退出）共用同一份空汇总，每页只算一次。
    empty_metrics = public_preparation_metrics(preparation_metrics([]))
    items = [_batch_row(source, key, item, remaining.get(item["batch_ref"]), empty_metrics) for item in selected]
    return {
        "run_ref": source.run["run_ref"],
        "scope": source.scope,
        "baseline": source.baseline,
        "candidate": {"candidate_ref": key, "label": candidate["label"]},
        "source": {
            "role": "completion_anchor",
            "grain": "full_admission_per_candidate_batch",
            "candidate_ref": key,
            "available": True,
            "reason": None,
        },
        "filters": filters,
        "items": items,
        "page": page_dict(page, size, total, has_more=offset + size < total),
        "summary": compact_completion(scope, _remaining_drill(source, key, has_remaining)),
        "metric_version": METRIC_VERSION,
    }


def load_completion_batches(
    conn,
    run_ref,
    *,
    bind_snapshot,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    snapshot = bind_snapshot(decision_snapshot_scope(source, filters=filters), source.state())
    completion_page = read_completion_page(source, filters, page=page, size=size)
    return sealed_load(source, snapshot, completion_batches, filters, completion_page)
