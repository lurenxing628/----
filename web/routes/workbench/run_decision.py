"""同次候选总览与下载共用一个比较投影。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import Any, Callable, Dict, Hashable, List, Mapping, Optional, Tuple

from flask import current_app, g, send_file

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_candidate import MAX_RESPONSE_BYTES, reference, reject
from core.models.workbench_terms import DECISION_FILTER_FIELD_LABELS
from core.services.workbench.decision_file_export import write_decision_xlsx
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run.decision import load_run_decision, load_run_decision_summary
from core.services.workbench.run.decision_completion_queries import (
    load_completion_batches,
    normalize_completion_filters,
)
from core.services.workbench.run.decision_export import read_decision_export, write_run_decision_export
from core.services.workbench.run.decision_preparation_queries import (
    load_preparation_details,
    normalize_preparation_filters,
)
from core.services.workbench.run.decision_process import (
    load_process_details,
    normalize_process_filters,
)
from core.services.workbench.run.decision_queries import (
    load_decision_details,
    normalize_filters,
    parse_page,
    snapshot_detail_filters,
)
from core.services.workbench.run.decision_resource_workspace import (
    ResourceWorkspaceLoad,
    load_resource_workspace,
    parse_resource_workspace_query,
)
from core.services.workbench.run.decision_resources import (
    AdmittedResourceFilters,
    admit_resource_filters,
    check_resource_window_bounds,
    load_resource_details,
    parse_heatmap_size,
)
from core.services.workbench.run.decision_session import (
    DecisionLoad,
    known_decision_fields,
    known_process_filters,
    known_resource_filters,
    read_run_version,
)
from core.services.workbench.run.decision_source import AdmittedDecisionQuery, admit_decision_query
from core.services.workbench.run.decision_workspace import (
    ReferenceWorkspaceBase,
    load_reference_workspace,
    load_reference_workspace_base,
    project_reference_workspace_from_base,
)
from core.shared.strict_json import clone_json
from web.api_responses import (
    checked_query_response,
    deferred_envelope_tail,
    encode_json_bytes,
    encode_object_with_preencoded_field,
    query_envelope_chunks,
    query_envelope_tail,
    query_success_bytes,
    query_success_issued_bytes,
    query_success_issued_chunks,
)
from web.read_cache import CachedRejection, CachedValue, get_read_cache

from .api_responses import api_endpoint, rejection_payload
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    ReadBinding,
    current_snapshot_time,
    fact_value,
    issue_read_facts,
    issue_read_facts_text,
    rebind_read_facts_text,
    rebind_read_snapshot,
    resolve_read_snapshot,
)
from .request_json import single_value_arguments

_QUERY = (
    "comparison_mode",
    "reference_candidate_ref",
    "selected_candidate_ref",
    "range_start",
    "range_end",
    "resource_view",
)
_FILTERS = (
    "batch_ref",
    "resource_ref",
    "change_kind",
    "sort",
    "order",
    "delivery_filter",
    "color_tier",
    "selected_batch_ref",
)
_RESOURCE_PERIOD_FILTERS = ("grain", "pressure_threshold", "display_start", "display_end", "bucket_start", "bucket_end")


# summary, resource view, effective query, resource error, both scope texts, state, token dropped, view read, defaults
_WorkspaceRaw = Tuple[
    Dict[str, Any],
    Optional[Dict[str, Any]],
    Dict[str, Any],
    Optional[WorkbenchCommandRejected],
    str,
    Optional[str],
    Tuple[str, bytes],
    bool,
    bool,
    Optional[Tuple[Optional[str], ...]],
]


@dataclass(frozen=True)
class _CachedDecisionEntry:
    data_bytes: bytes
    scope_text: str
    state_fingerprint: Tuple[str, bytes]

    def encoded_byte_count(self) -> int:
        return (
            len(self.data_bytes)
            + len(self.scope_text.encode("utf-8"))
            + len(self.state_fingerprint[0])
            + len(self.state_fingerprint[1])
        )


@dataclass(frozen=True)
class _CachedResourceWorkspaceEntry:
    prefix_bytes: bytes
    mid_bytes: bytes
    suffix_bytes: bytes
    summary_scope_text: str
    resource_scope_text: Optional[str]
    state_fingerprint: Tuple[str, bytes]
    eq_prefix_bytes: bytes
    eq_suffix_bytes: bytes
    dropped_resource_token: bool
    resource_loaded: bool
    resource_data_bytes: Optional[bytes]
    resource_view_error: Optional[CachedRejection]
    resource_error_bytes: Optional[bytes]

    def encoded_byte_count(self) -> int:
        total = (
            len(self.prefix_bytes)
            + len(self.mid_bytes)
            + len(self.suffix_bytes)
            + len(self.summary_scope_text.encode("utf-8"))
            + len(self.state_fingerprint[0])
            + len(self.state_fingerprint[1])
            + len(self.eq_prefix_bytes)
            + len(self.eq_suffix_bytes)
        )
        if self.resource_scope_text is not None:
            total += len(self.resource_scope_text.encode("utf-8"))
        if self.resource_data_bytes is not None:
            total += len(self.resource_data_bytes)
        if self.resource_view_error is not None:
            total += len(self.resource_view_error.message.encode("utf-8"))
            if self.resource_view_error.conflicts_json is not None:
                total += len(self.resource_view_error.conflicts_json.encode("utf-8"))
        return total


@dataclass(frozen=True)
class _CachedReferenceWorkspaceBase:
    base: ReferenceWorkspaceBase
    state_fp: Tuple[str, bytes]
    gantt_graph_bytes: bytes


def _query(allowed) -> Dict[str, str]:
    return single_value_arguments(allowed, message="比较条件含重复或不支持的项，请重新选择比较范围。", status=422)


def _response_bytes(data_bytes: bytes, snapshot):
    return query_success_bytes(
        data_bytes, snapshot, byte_limit=MAX_RESPONSE_BYTES, too_large_code="candidate_capacity_exceeded"
    )


def _base_query_key(
    base: Mapping[str, str],
    *,
    default_comparison_mode: Optional[str] = None,
    defaults: Optional[Tuple[Optional[str], ...]] = None,
) -> Tuple[Optional[str], ...]:
    raw_mode = base.get("comparison_mode", default_comparison_mode)
    reference_ref = base.get("reference_candidate_ref")
    selected_ref = base.get("selected_candidate_ref")
    range_start = base.get("range_start")
    range_end = base.get("range_end")
    comparison_mode: Optional[str] = "candidates" if raw_mode is None and reference_ref is not None else raw_mode
    if defaults is not None:
        default_mode, default_selected, default_candidates_ref, default_start, default_end = defaults
        if comparison_mode is None:
            comparison_mode = default_mode
        if selected_ref is None:
            selected_ref = default_selected
        if comparison_mode == "candidates" and reference_ref is None:
            reference_ref = default_candidates_ref
        if range_start is None and range_end is None:
            range_start, range_end = default_start, default_end
    return (
        comparison_mode,
        reference_ref,
        selected_ref,
        range_start,
        range_end,
        base.get("resource_view", "selected_batches"),
    )


def _extract_run_defaults(
    base_query: Mapping[str, str],
    scope: Mapping[str, Any],
    data: Mapping[str, Any],
    *,
    default_comparison_mode: Optional[str] = None,
) -> Optional[Tuple[Optional[str], ...]]:
    if base_query.get("range_start") is not None or base_query.get("range_end") is not None:
        return None
    if "selection_basis" in data:
        basis = data["selection_basis"]
        default_selected = basis["selected_candidate_ref"]
        strategy_cards = basis["strategy_cards"]
        if strategy_cards is not None:
            default_comparison = strategy_cards["default_comparison"]
            default_mode = default_comparison["comparison_mode"]
            default_candidates_ref = (
                default_comparison["reference_candidate_ref"]
                if default_comparison["reference_candidate_ref"] is not None
                else default_selected
            )
        else:
            default_mode = "candidates"
            default_candidates_ref = default_selected
        return (default_mode, default_selected, default_candidates_ref, scope["range_start"], scope["range_end"])
    if (
        base_query.get("comparison_mode", default_comparison_mode) is None
        and base_query.get("selected_candidate_ref") is None
        and base_query.get("reference_candidate_ref") is None
    ):
        default_mode = scope["comparison_mode"]
        default_selected = scope["selected_candidate_ref"]
        default_candidates_ref = (
            scope["reference"]["candidate_ref"] if default_mode == "candidates" else default_selected
        )
        return (default_mode, default_selected, default_candidates_ref, scope["range_start"], scope["range_end"])
    return None


def _decision_cache_key(
    projection_id: str,
    version_key: Hashable,
    base_key: Tuple[Optional[str], ...],
    extra_key: Hashable = None,
) -> Tuple[Any, ...]:
    return ("decision", projection_id, version_key, base_key, extra_key)


def _admit_base_query(
    base_query: Mapping[str, str],
    *,
    default_comparison_mode: Optional[str] = None,
) -> AdmittedDecisionQuery:
    return admit_decision_query(
        comparison_mode=base_query.get("comparison_mode", default_comparison_mode),
        reference_candidate_ref=base_query.get("reference_candidate_ref"),
        selected_candidate_ref=base_query.get("selected_candidate_ref"),
        range_start=base_query.get("range_start"),
        range_end=base_query.get("range_end"),
        resource_view=base_query.get("resource_view", "selected_batches"),
    )


def _run_nonterminal_decision_read(
    *,
    token: Optional[str],
    binding: Optional[ReadBinding],
    as_of_text: str,
    load_fn: Callable[[Callable[[Any, Any], Any]], DecisionLoad],
):
    bound_nonterminal: List[Tuple[Any, Any]] = []

    def binder(scope, state):
        if token is not None:
            return rebind_read_snapshot(scope, state, token, binding=binding)
        bound_nonterminal.append((scope, state))
        return None

    with PLAN_READ_SLOTS.slot():
        # 读快照只包住读取；投影在快照关闭后进行。
        with candidate_read_snapshot(g.db):
            loaded = load_fn(binder)
        data = loaded.project()
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=loaded.snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts(
            bound_nonterminal[0][0], fact_value(bound_nonterminal[0][1]), as_of=as_of_text
        ),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
    )


def _cached_decision_read(
    projection_id: str,
    run_ref: str,
    base_query: Mapping[str, str],
    *,
    token: Optional[str],
    run_loader: Callable[..., DecisionLoad],
    parse_extra: Optional[Callable[[AdmittedDecisionQuery], Tuple[Hashable, Any]]] = None,
    known_view: Callable[[AdmittedDecisionQuery, Any], Tuple[Dict[str, Any], Optional[Mapping[str, Any]]]],
    default_comparison_mode: Optional[str] = None,
):
    admitted_query = _admit_base_query(base_query, default_comparison_mode=default_comparison_mode)
    extra_key, parsed = (None, None) if parse_extra is None else parse_extra(admitted_query)
    binding = None if token is None else resolve_read_snapshot(token)
    as_of_text = "" if token is not None else current_snapshot_time().isoformat(timespec="seconds")
    probe_version, is_terminal = read_run_version(g.db, run_ref)
    if binding is not None and probe_version is not None:
        binding.require_scope_fields(*known_view(admitted_query, parsed))
    if not is_terminal:
        return _run_nonterminal_decision_read(
            token=token,
            binding=binding,
            as_of_text=as_of_text,
            load_fn=lambda binder: run_loader(binder, admitted_query, parsed),
        )

    cache = get_read_cache(current_app)
    defaults = cache.get_run_defaults(probe_version)
    base_key = _base_query_key(
        base_query,
        default_comparison_mode=default_comparison_mode,
        defaults=defaults,
    )
    probe_key = _decision_cache_key(projection_id, probe_version, base_key, extra_key)
    admit_binding: Optional[Callable[[Tuple[str, Tuple[str, bytes]]], Optional[Dict[str, Any]]]] = None
    if token is not None:
        req_token = token

        def _admit_binding(binding_fact: Tuple[str, Tuple[str, bytes]]) -> Dict[str, Any]:
            fact_scope_text, fact_fp = binding_fact
            return rebind_read_facts_text(fact_scope_text, fact_fp, req_token, binding=binding)

        admit_binding = _admit_binding

    def load(
        _ctx: Any,
        publish_binding: Callable[[Tuple[str, Tuple[str, bytes]]], Optional[Dict[str, Any]]],
    ) -> Tuple[DecisionLoad, Tuple[Dict[str, Any], str, Tuple[str, bytes]]]:
        captured: List[Tuple[Dict[str, Any], str, Tuple[str, bytes]]] = []

        def capture(scope: Dict[str, Any], state: Any) -> Optional[Dict[str, Any]]:
            scope_text = content_text(scope)
            state_fp = fact_value(state)
            snapshot = publish_binding((scope_text, state_fp))
            captured.append((scope, scope_text, state_fp))
            return snapshot

        return run_loader(capture, admitted_query, parsed), captured[0]

    def project(
        loaded: Tuple[DecisionLoad, Tuple[Dict[str, Any], str, Tuple[str, bytes]]],
    ) -> Tuple[Any, str, Tuple[str, bytes], Optional[Tuple[Optional[str], ...]]]:
        view, (scope, scope_text, state_fp) = loaded
        data = view.project()
        observed_defaults = _extract_run_defaults(
            base_query, scope, data, default_comparison_mode=default_comparison_mode
        )
        return data, scope_text, state_fp, observed_defaults

    def encode(
        raw: Tuple[Any, str, Tuple[str, bytes], Optional[Tuple[Optional[str], ...]]],
    ) -> CachedValue[_CachedDecisionEntry]:
        data, scope_text, state_fp, observed_defaults = raw
        data_bytes = encode_json_bytes(data)
        cached_entry = _CachedDecisionEntry(
            data_bytes=data_bytes,
            scope_text=scope_text,
            state_fingerprint=state_fp,
        )
        store_key: Optional[Tuple[Any, ...]] = None
        if observed_defaults is not None and defaults is None:
            canonical_base_key = _base_query_key(
                base_query,
                default_comparison_mode=default_comparison_mode,
                defaults=observed_defaults,
            )
            store_key = _decision_cache_key(projection_id, probe_version, canonical_base_key, extra_key)
        return CachedValue.encoded_bytes(
            cached_entry,
            store_key=store_key,
            run_defaults=observed_defaults if observed_defaults is not None else defaults,
            version_key=probe_version,
        )

    entry: _CachedDecisionEntry = cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: candidate_read_snapshot(g.db),
        read_actual_key=lambda _ctx: probe_key,
        load=load,
        project=project,
        encode=encode,
        admit_binding=admit_binding,
    )
    if token is not None:
        snapshot = rebind_read_facts_text(entry.scope_text, entry.state_fingerprint, token, binding=binding)
        return _response_bytes(entry.data_bytes, snapshot)
    return query_success_issued_bytes(
        entry.data_bytes,
        snapshot=None,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts_text(entry.scope_text, entry.state_fingerprint, as_of=as_of_text),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
    )


def _split_query(values: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    base = {key: values[key] for key in _QUERY if key in values}
    rest = {key: val for key, val in values.items() if key not in _QUERY}
    return base, rest


def _read(run_ref: str, projection_id: str, reader):
    reference(run_ref)
    values = _query(_QUERY + ("snapshot_ref",))
    token = values.pop("snapshot_ref", None)
    query = {key: values[key] for key in _QUERY if key in values}
    return _cached_decision_read(
        projection_id,
        run_ref,
        query,
        token=token,
        known_view=lambda query, _parsed: (known_decision_fields("run-decision", run_ref, query), None),
        run_loader=lambda binder, admitted_query, _parsed: reader(
            g.db, run_ref, bind_snapshot=binder, admitted_query=admitted_query
        ),
    )


def _detail(run_ref: str, section: str):
    reference(run_ref)
    filter_keys = DECISION_FILTER_FIELD_LABELS[section].keys()
    values = _query((*_QUERY, *filter_keys, "page", "size", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base, extra = _split_query(values)

    def parse_extra(admitted_query: AdmittedDecisionQuery) -> Tuple[Hashable, Tuple[Dict[str, Any], int, int]]:
        filters = normalize_filters(section, **{key: extra[key] for key in filter_keys if key in extra})
        page = parse_page(extra.get("page", 1))
        size = parse_page(extra.get("size", 20), size=True)
        admitted_query.require_selected("明细需要指定所选候选方案。")
        return (tuple(sorted(filters.items())), page, size), (filters, page, size)

    return _cached_decision_read(
        section,
        run_ref,
        base,
        token=token,
        parse_extra=parse_extra,
        known_view=lambda query, parsed: (
            known_decision_fields("run-decision", run_ref, query),
            snapshot_detail_filters(parsed[0]),
        ),
        run_loader=lambda binder, admitted_query, parsed: load_decision_details(
            g.db,
            run_ref,
            section,
            bind_snapshot=binder,
            filters=parsed[0],
            admitted_query=admitted_query,
            page=parsed[1],
            size=parsed[2],
        ),
    )


@api_endpoint
def run_decision_batches(run_ref):
    return _detail(run_ref, "batches")


@api_endpoint
def run_decision_operations(run_ref):
    return _detail(run_ref, "operations")


@api_endpoint
def run_decision_completion_batches(run_ref):
    reference(run_ref)
    values = _query(_QUERY + ("completion_filter", "sort", "order", "page", "size", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base, extra = _split_query(values)

    def parse_extra(_admitted_query: AdmittedDecisionQuery) -> Tuple[Hashable, Tuple[Dict[str, Any], int, int]]:
        filters = normalize_completion_filters(
            **{key: extra[key] for key in ("completion_filter", "sort", "order") if key in extra}
        )
        page = parse_page(extra.get("page", 1))
        size = parse_page(extra.get("size", 20), size=True)
        return (tuple(sorted(filters.items())), page, size), (filters, page, size)

    return _cached_decision_read(
        "completion_batches",
        run_ref,
        base,
        token=token,
        parse_extra=parse_extra,
        known_view=lambda query, parsed: (known_decision_fields("run-decision", run_ref, query), parsed[0]),
        run_loader=lambda binder, admitted_query, parsed: load_completion_batches(
            g.db,
            run_ref,
            bind_snapshot=binder,
            filters=parsed[0],
            page=parsed[1],
            size=parsed[2],
            admitted_query=admitted_query,
        ),
    )


@api_endpoint
def run_decision_process(run_ref):
    reference(run_ref)
    values = _query(_QUERY + ("process_candidate_ref", "objective", "sort", "order", "page", "size", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base, extra = _split_query(values)

    def parse_extra(_admitted_query: AdmittedDecisionQuery) -> Tuple[Hashable, Tuple[Dict[str, Any], int, int]]:
        filters = normalize_process_filters(
            **{key: extra[key] for key in ("process_candidate_ref", "objective", "sort", "order") if key in extra}
        )
        page = parse_page(extra.get("page", 1))
        size = parse_page(extra.get("size", 20), size=True)
        return (tuple(sorted(filters.items())), page, size), (filters, page, size)

    return _cached_decision_read(
        "process",
        run_ref,
        base,
        token=token,
        parse_extra=parse_extra,
        known_view=lambda query, parsed: (
            known_decision_fields("run-decision", run_ref, query),
            known_process_filters(parsed[0]),
        ),
        run_loader=lambda binder, admitted_query, parsed: load_process_details(
            g.db,
            run_ref,
            bind_snapshot=binder,
            filters=parsed[0],
            page=parsed[1],
            size=parsed[2],
            admitted_query=admitted_query,
        ),
    )


def _preparation_detail(run_ref: str, section: str):
    reference(run_ref)
    filters_allowed = ("machine_ref", "sort", "order") + (
        ("batch_ref", "allocation_state", "work_scope") if section == "preparation" else ("event_side",)
    )
    values = _query(_QUERY + filters_allowed + ("page", "size", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base, extra = _split_query(values)

    def parse_extra(admitted_query: AdmittedDecisionQuery) -> Tuple[Hashable, Tuple[Dict[str, Any], int, int]]:
        filters = normalize_preparation_filters(section, **{key: extra[key] for key in filters_allowed if key in extra})
        page = parse_page(extra.get("page", 1))
        size = parse_page(extra.get("size", 20), size=True)
        admitted_query.require_selected("明细需要指定所选候选方案。")
        return (tuple(sorted(filters.items())), page, size), (filters, page, size)

    return _cached_decision_read(
        section,
        run_ref,
        base,
        token=token,
        parse_extra=parse_extra,
        known_view=lambda query, parsed: (known_decision_fields("run-decision", run_ref, query), parsed[0]),
        run_loader=lambda binder, admitted_query, parsed: load_preparation_details(
            g.db,
            run_ref,
            bind_snapshot=binder,
            filters=parsed[0],
            admitted_query=admitted_query,
            page=parsed[1],
            size=parsed[2],
        ),
    )


@api_endpoint
def run_decision_preparation(run_ref):
    return _preparation_detail(run_ref, "preparation")


@api_endpoint
def run_decision_changeovers(run_ref):
    return _preparation_detail(run_ref, "changeovers")


def _resource_detail(run_ref: str, section: str):
    reference(run_ref)
    filters_allowed = ("resource_kind", "resource_ref", "grain", "pressure_threshold") + (
        ("pressure_filter", "sort", "order", "heatmap_page", "heatmap_size", "display_start", "display_end")
        if section == "resources"
        else ("bucket_start", "bucket_end")
    )
    values = _query(_QUERY + filters_allowed + ("page", "size", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base, extra = _split_query(values)
    projection_id = "resources" if section == "resources" else "resource_days"

    def parse_extra(
        admitted_query: AdmittedDecisionQuery,
    ) -> Tuple[Hashable, Tuple[AdmittedResourceFilters, Optional[Tuple[datetime, datetime]], int, int, int, int]]:
        filter_names = (
            "resource_kind",
            "resource_ref",
            "pressure_filter",
            "sort",
            "order",
            "grain",
            "pressure_threshold",
            "display_start",
            "display_end",
            "bucket_start",
            "bucket_end",
        )
        admitted_filters = admit_resource_filters(section, **{key: extra[key] for key in filter_names if key in extra})
        page = parse_page(extra.get("page", 1))
        size = parse_page(extra.get("size", 20), size=True)
        heatmap_page = 1 if section == "resource-days" else parse_page(extra.get("heatmap_page", 1))
        heatmap_size = 14 if section == "resource-days" else parse_heatmap_size(extra.get("heatmap_size", 14))
        admitted_query.require_selected("资源明细需要指定所选候选方案。")
        focus_window = (
            check_resource_window_bounds((admitted_query.window.start, admitted_query.window.end), admitted_filters)
            if admitted_query.window is not None
            else None
        )
        return (
            (tuple(sorted(admitted_filters.filters.items())), page, size, heatmap_page, heatmap_size),
            (admitted_filters, focus_window, page, size, heatmap_page, heatmap_size),
        )

    return _cached_decision_read(
        projection_id,
        run_ref,
        base,
        token=token,
        parse_extra=parse_extra,
        known_view=lambda query, parsed: (
            known_decision_fields("run-decision", run_ref, query),
            known_resource_filters(parsed[0].filters),
        ),
        run_loader=lambda binder, admitted_query, parsed: load_resource_details(
            g.db,
            run_ref,
            bind_snapshot=binder,
            admitted_filters=parsed[0],
            admitted_query=admitted_query,
            focus_window=parsed[1],
            page=parsed[2],
            size=parsed[3],
            heatmap_page=parsed[4],
            heatmap_size=parsed[5],
        ),
    )


@api_endpoint
def run_decision_resources(run_ref):
    return _resource_detail(run_ref, "resources")


@api_endpoint
def run_decision_resource_days(run_ref):
    return _resource_detail(run_ref, "resource-days")


@api_endpoint
def run_decision_reference_workspace(run_ref):
    reference(run_ref)
    values = _query(_QUERY + ("batch_ref", "snapshot_ref"))
    token = values.pop("snapshot_ref", None)
    base_query, extra = _split_query(values)
    admitted_query = _admit_base_query(base_query, default_comparison_mode="admission_official")
    admitted_query.require_official_selected("查看排产时的正式计划时间轴需要指定所选方案和正式计划对比基准。")
    batch_ref = extra.get("batch_ref")
    if batch_ref is not None:
        reference(batch_ref)

    binding = None if token is None else resolve_read_snapshot(token)
    as_of_text = "" if token is not None else current_snapshot_time().isoformat(timespec="seconds")
    probe_version, is_terminal = read_run_version(g.db, run_ref)
    if binding is not None and probe_version is not None:
        binding.require_scope_fields(
            {**known_decision_fields("run-decision-reference", run_ref, admitted_query), "batch_ref": batch_ref},
            None,
        )
    if not is_terminal:
        return _run_nonterminal_decision_read(
            token=token,
            binding=binding,
            as_of_text=as_of_text,
            load_fn=lambda binder: load_reference_workspace(
                g.db,
                run_ref,
                bind_snapshot=binder,
                admitted_query=admitted_query,
                batch_ref=batch_ref,
            ),
        )

    assert admitted_query.selected_candidate_ref is not None
    selected_ref = admitted_query.selected_candidate_ref
    cache = get_read_cache(current_app)
    ref_base_key = ("reference_workspace_base", probe_version, admitted_query.resource_view)
    cached_entry: Optional[_CachedReferenceWorkspaceBase] = cache.get_cached(ref_base_key)
    if cached_entry is None:
        if CandidateStore(g.db).candidate_run(selected_ref) != run_ref:
            reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)

        admit_ref_binding: Optional[Callable[[Tuple[Dict[str, Any], str, str, Tuple[str, bytes]]], Any]] = None
        if token is not None:
            req_token = token
            req_window = admitted_query.window

            def _admit_ref_binding(
                binding_fact: Tuple[Dict[str, Any], str, str, Tuple[str, bytes]],
            ) -> Any:
                fact_scope_template, fact_default_start, fact_default_end, fact_state_fp = binding_fact
                if req_window is not None:
                    req_start = req_window.start.isoformat()
                    req_end = req_window.end.isoformat()
                else:
                    req_start = fact_default_start
                    req_end = fact_default_end
                req_scope_text = content_text(
                    {
                        "kind": "run-decision-reference",
                        **fact_scope_template,
                        "selected_candidate_ref": selected_ref,
                        "range_start": req_start,
                        "range_end": req_end,
                        "batch_ref": batch_ref,
                    }
                )
                return rebind_read_facts_text(req_scope_text, fact_state_fp, req_token, binding=binding)

            admit_ref_binding = _admit_ref_binding

        def _load_base(
            _ctx: Any,
            publish_binding: Callable[[Tuple[Dict[str, Any], str, str, Tuple[str, bytes]]], Any],
        ) -> DecisionLoad:
            def _admit_default_scope(
                scope_template: Dict[str, Any],
                default_start: str,
                default_end: str,
                state_dict: Dict[str, Any],
            ) -> Tuple[str, bytes]:
                state_fp = fact_value(state_dict)
                publish_binding((scope_template, default_start, default_end, state_fp))
                return state_fp

            return load_reference_workspace_base(
                g.db,
                run_ref,
                resource_view=admitted_query.resource_view,
                admit_default_scope=_admit_default_scope,
            )

        def _project_base(
            loaded: DecisionLoad,
        ) -> Tuple[ReferenceWorkspaceBase, Dict[str, Any], Tuple[str, bytes]]:
            compact_base, raw_gantt_graph = loaded.project()
            return compact_base, raw_gantt_graph, loaded.snapshot

        def _encode_base(
            raw: Tuple[ReferenceWorkspaceBase, Dict[str, Any], Tuple[str, bytes]],
        ) -> CachedValue[_CachedReferenceWorkspaceBase]:
            compact_base, raw_gantt_graph, state_fp = raw
            graph_bytes = encode_json_bytes(raw_gantt_graph)
            payload = _CachedReferenceWorkspaceBase(
                base=compact_base,
                state_fp=state_fp,
                gantt_graph_bytes=graph_bytes,
            )
            return CachedValue.structured_snapshot(
                payload,
                version_key=probe_version,
            )

        cached_entry = cache.get_or_compute(
            ref_base_key,
            slot_budget=PLAN_READ_SLOTS,
            open_snapshot=lambda: candidate_read_snapshot(g.db),
            read_actual_key=lambda _ctx: ref_base_key,
            load=_load_base,
            project=_project_base,
            encode=_encode_base,
            admit_binding=admit_ref_binding,
        )

    ref_base = cached_entry.base
    if selected_ref not in ref_base.valid_candidate_refs:
        if CandidateStore(g.db).candidate_run(selected_ref) != run_ref:
            reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)
        corrupt()
    if batch_ref is not None and batch_ref not in ref_base.batch_ref_set:
        reject("entity_not_found", "该批次不在这次排产的归档范围，请重新选择。", 404)

    if admitted_query.window is not None:
        range_start = admitted_query.window.start.isoformat()
        range_end = admitted_query.window.end.isoformat()
        window_bounds = (admitted_query.window.start, admitted_query.window.end)
    else:
        range_start = ref_base.default_range_start
        range_end = ref_base.default_range_end
        window_bounds = ref_base.default_window_bounds
    scope = {
        **clone_json(ref_base.scope_template),
        "selected_candidate_ref": selected_ref,
        "range_start": range_start,
        "range_end": range_end,
    }
    scope_text = content_text({"kind": "run-decision-reference", **scope, "batch_ref": batch_ref})
    snapshot = (
        rebind_read_facts_text(scope_text, cached_entry.state_fp, token, binding=binding) if token is not None else None
    )
    data_without_graph = project_reference_workspace_from_base(
        ref_base,
        scope=scope,
        window_bounds=window_bounds,
        selected_ref=selected_ref,
        batch_ref=batch_ref,
    )
    chunks = encode_object_with_preencoded_field(data_without_graph, "gantt_graph", cached_entry.gantt_graph_bytes)
    return query_success_issued_chunks(
        chunks,
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=lambda: issue_read_facts_text(scope_text, cached_entry.state_fp, as_of=as_of_text),
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
    )


@api_endpoint
def run_decision(run_ref):
    return _read(run_ref, "overview", load_run_decision)


@api_endpoint
def run_decision_summary(run_ref):
    return _read(run_ref, "summary", load_run_decision_summary)


def _resource_workspace_binder(
    summary_token, summary_binding, captured_scopes: List[Tuple[str, Optional[str], Tuple[str, bytes]]]
):
    """Rebind provided tokens immediately (the summary token from its binding resolved once at the request entry);
    defer fresh token issuance until response byte checks pass."""

    def bind(scope, state, resource):
        summary_scope_text = content_text(scope)
        state_fp = fact_value(state)
        snapshot = (
            rebind_read_facts_text(summary_scope_text, state_fp, summary_token, binding=summary_binding)
            if summary_token is not None
            else None
        )
        resource_snapshot, error = None, None
        resource_scope_text = None
        if resource is not None:
            filters, token = resource
            resource_scope_text = content_text({**scope, "filters": filters})
            if token is not None:
                try:
                    resource_snapshot = rebind_read_facts_text(resource_scope_text, state_fp, token)
                except WorkbenchCommandRejected as exc:
                    error = exc
        captured_scopes.append((summary_scope_text, resource_scope_text, state_fp))
        return snapshot, resource_snapshot, error, resource is not None and error is None

    return bind


def _resource_error(error):
    return {**rejection_payload(error), "status": error.status}


def _send_resource_workspace_chunks(
    *,
    prefix_bytes: bytes,
    mid_bytes: bytes,
    suffix_bytes: bytes,
    eq_prefix_bytes: bytes,
    eq_suffix_bytes: bytes,
    effective_resource_token: Optional[str],
    summary_scope_text: str,
    resource_scope_text: Optional[str],
    state_fp: Tuple[str, bytes],
    snapshot: Optional[Dict[str, Any]],
    resource_snapshot: Optional[Dict[str, Any]],
    resource_error: Optional[WorkbenchCommandRejected],
    resource_error_bytes: Optional[bytes],
    resource_data_bytes: Optional[bytes],
):
    if snapshot is not None:
        shared_as_of_text = snapshot["as_of"]
    elif resource_snapshot is not None:
        shared_as_of_text = resource_snapshot["as_of"]
    else:
        shared_as_of_text = current_snapshot_time().isoformat(timespec="seconds")

    resource_query_chunks: Tuple[bytes, ...] = (
        (
            eq_prefix_bytes,
            b',"snapshot_ref":',
            encode_json_bytes(effective_resource_token),
            b",",
            eq_suffix_bytes,
        )
        if effective_resource_token is not None
        else (eq_prefix_bytes, b",", eq_suffix_bytes)
    )

    res_deferred_tail: Optional[Tuple[bytes, bytes]] = None
    if resource_error is not None:
        res_pre_chunks: Tuple[bytes, ...] = (encode_json_bytes(_resource_error(resource_error)),)
        res_bytes_len = len(res_pre_chunks[0])
    elif resource_error_bytes is not None:
        res_pre_chunks = (resource_error_bytes,)
        res_bytes_len = len(resource_error_bytes)
    elif resource_data_bytes is not None and resource_snapshot is not None:
        res_pre_chunks = query_envelope_chunks((resource_data_bytes,), resource_snapshot)
        res_bytes_len = sum(len(chunk) for chunk in res_pre_chunks)
    elif resource_data_bytes is not None and resource_scope_text is not None:
        res_prefix, res_suffix, res_tail_len = deferred_envelope_tail(shared_as_of_text)
        res_pre_chunks = ()
        res_deferred_tail = (res_prefix, res_suffix)
        res_bytes_len = len(b'{"data":') + len(resource_data_bytes) + res_tail_len
    else:
        res_pre_chunks = (b"null",)
        res_bytes_len = 4

    data_len = (
        len(prefix_bytes)
        + sum(len(chunk) for chunk in resource_query_chunks)
        + len(mid_bytes)
        + res_bytes_len
        + len(suffix_bytes)
    )
    if snapshot is not None:
        outer_tail = query_envelope_tail(snapshot)
        outer_deferred_tail: Optional[Tuple[bytes, bytes]] = None
        total = len(b'{"data":') + data_len + len(outer_tail)
    else:
        outer_prefix, outer_suffix, outer_tail_len = deferred_envelope_tail(shared_as_of_text)
        outer_tail = b""
        outer_deferred_tail = (outer_prefix, outer_suffix)
        total = len(b'{"data":') + data_len + outer_tail_len

    if total > MAX_RESPONSE_BYTES:
        raise WorkbenchCommandRejected(
            "candidate_capacity_exceeded",
            "这次要读的数据超过上限，请缩小范围后重试。",
            413,
        )

    if res_deferred_tail is not None and resource_scope_text is not None and resource_data_bytes is not None:
        issued_resource = issue_read_facts_text(resource_scope_text, state_fp, as_of=shared_as_of_text)
        resource_result_chunks: Tuple[bytes, ...] = (
            b'{"data":',
            resource_data_bytes,
            res_deferred_tail[0],
            issued_resource["snapshot_ref"].encode("ascii"),
            res_deferred_tail[1],
        )
    else:
        resource_result_chunks = res_pre_chunks

    data_chunks = (
        prefix_bytes,
        *resource_query_chunks,
        mid_bytes,
        *resource_result_chunks,
        suffix_bytes,
    )
    if outer_deferred_tail is not None:
        issued_summary = issue_read_facts_text(summary_scope_text, state_fp, as_of=shared_as_of_text)
        parts: Tuple[bytes, ...] = (
            b'{"data":',
            *data_chunks,
            outer_deferred_tail[0],
            issued_summary["snapshot_ref"].encode("ascii"),
            outer_deferred_tail[1],
        )
    else:
        parts = (b'{"data":', *data_chunks, outer_tail)
    return checked_query_response(parts, total)


def _encode_resource_workspace_template(summary: Mapping[str, Any]) -> Tuple[bytes, bytes, bytes]:
    """Pre-encode ``summary`` into 3 fixed canonical JSON slices around ``resource_query`` and ``resource_result``."""
    before: List[bytes] = []
    between: List[bytes] = []
    after: List[bytes] = []
    for key, value in sorted(summary.items()):
        pair = encode_json_bytes(key) + b":" + encode_json_bytes(value)
        if key < "resource_query":
            before.append(pair)
        elif key < "resource_result":
            between.append(pair)
        else:
            after.append(pair)
    prefix = b"{" + b",".join(before) + (b"," if before else b"") + b'"resource_query":'
    mid = (b"," + b",".join(between) if between else b"") + b',"resource_result":'
    suffix = (b"," + b",".join(after) if after else b"") + b"}"
    return prefix, mid, suffix


def _encode_effective_query_slices(effective_no_token: Mapping[str, Any]) -> Tuple[bytes, bytes]:
    """Pre-encode ``effective_no_token`` as (prefix, suffix) split around ``"snapshot_ref"``."""
    before: List[bytes] = []
    after: List[bytes] = []
    for key, value in sorted(effective_no_token.items()):
        pair = encode_json_bytes(key) + b":" + encode_json_bytes(value)
        if key < "snapshot_ref":
            before.append(pair)
        else:
            after.append(pair)
    return b"{" + b",".join(before), b",".join(after) + b"}"


@api_endpoint
def run_decision_resource_workspace(run_ref):
    reference(run_ref)
    fields = (
        "resource_kind",
        "resource_ref",
        "grain",
        "pressure_threshold",
        "pressure_filter",
        "sort",
        "order",
        "page",
        "size",
        "heatmap_page",
        "heatmap_size",
        "display_start",
        "display_end",
    )
    values = _query(_QUERY + fields + ("snapshot_ref", "resource_snapshot_ref"))
    summary_token = values.pop("snapshot_ref", None)
    resource_token = values.pop("resource_snapshot_ref", None)
    summary_query = {key: values[key] for key in _QUERY if key in values}
    resource_query_no_token = {key: values[key] for key in fields if key in values}

    admitted_summary_query = _admit_base_query(summary_query)
    saved_view, parsed_filters = parse_resource_workspace_query(resource_query_no_token)
    probe_version, is_terminal = read_run_version(g.db, run_ref)
    summary_binding = None if summary_token is None or probe_version is None else resolve_read_snapshot(summary_token)
    if summary_binding is not None:
        summary_binding.require_scope_fields(
            known_decision_fields("run-decision", run_ref, admitted_summary_query), filters=None
        )
    if not is_terminal:
        captured_nonterminal: List[Tuple[str, Optional[str], Tuple[str, bytes]]] = []
        with PLAN_READ_SLOTS.slot():
            with candidate_read_snapshot(g.db):
                workspace = load_resource_workspace(
                    g.db,
                    run_ref,
                    saved_view=saved_view,
                    admitted_filters=parsed_filters,
                    admitted_query=admitted_summary_query,
                    resource_token=resource_token,
                    bind_snapshot=_resource_workspace_binder(summary_token, summary_binding, captured_nonterminal),
                )
            data, resource_data, resource_error = workspace.project()
        prefix_bytes, mid_bytes, suffix_bytes = _encode_resource_workspace_template(data)
        eq_prefix_bytes, eq_suffix_bytes = _encode_effective_query_slices(workspace.effective)
        summary_scope_text, resource_scope_text, state_fp = captured_nonterminal[0]
        return _send_resource_workspace_chunks(
            prefix_bytes=prefix_bytes,
            mid_bytes=mid_bytes,
            suffix_bytes=suffix_bytes,
            eq_prefix_bytes=eq_prefix_bytes,
            eq_suffix_bytes=eq_suffix_bytes,
            effective_resource_token=None if workspace.dropped_token else resource_token,
            summary_scope_text=summary_scope_text,
            resource_scope_text=resource_scope_text,
            state_fp=state_fp,
            snapshot=workspace.snapshot,
            resource_snapshot=workspace.resource_snapshot,
            resource_error=resource_error,
            resource_error_bytes=None,
            resource_data_bytes=encode_json_bytes(resource_data) if resource_data is not None else None,
        )

    cache = get_read_cache(current_app)
    saved_view_key = tuple(sorted(saved_view.items()))

    def _load_entry(
        probe_key: Tuple[Any, ...],
        defaults: Optional[Tuple[Optional[str], ...]],
    ) -> _CachedResourceWorkspaceEntry:
        admit_binding: Optional[Callable[[Tuple[str, Tuple[str, bytes]]], Optional[Dict[str, Any]]]] = None
        if summary_token is not None:
            req_summary_token = summary_token

            def _admit_binding(binding_fact: Tuple[str, Tuple[str, bytes]]) -> Dict[str, Any]:
                fact_scope_text, fact_fp = binding_fact
                return rebind_read_facts_text(fact_scope_text, fact_fp, req_summary_token, binding=summary_binding)

            admit_binding = _admit_binding

        def load(
            _ctx: Any,
            publish_binding: Callable[[Tuple[str, Tuple[str, bytes]]], Optional[Dict[str, Any]]],
        ) -> Tuple[ResourceWorkspaceLoad, Tuple[str, Optional[str], Tuple[str, bytes]], bool]:
            captured: List[Tuple[str, Optional[str], Tuple[str, bytes]]] = []
            inner_stale = False

            def capture(scope: Dict[str, Any], state: Any, resource: Any):
                nonlocal inner_stale
                summary_scope_text = content_text(scope)
                state_fp = fact_value(state)
                summary_snapshot = publish_binding((summary_scope_text, state_fp))
                res_filters = resource[0] if resource is not None else None
                effective_res_token = resource[1] if resource is not None else None
                resource_scope_text = (
                    content_text({**scope, "filters": res_filters}) if res_filters is not None else None
                )
                resource_snapshot = None
                if resource_scope_text is not None and effective_res_token is not None:
                    try:
                        resource_snapshot = rebind_read_facts_text(resource_scope_text, state_fp, effective_res_token)
                    except WorkbenchCommandRejected as exc:
                        inner_stale = True
                        captured.append((summary_scope_text, resource_scope_text, state_fp))
                        return summary_snapshot, None, exc, False
                captured.append((summary_scope_text, resource_scope_text, state_fp))
                return summary_snapshot, resource_snapshot, None, resource is not None

            workspace = load_resource_workspace(
                g.db,
                run_ref,
                saved_view=saved_view,
                admitted_filters=parsed_filters,
                admitted_query=admitted_summary_query,
                resource_token=resource_token,
                bind_snapshot=capture,
            )
            return workspace, captured[0], inner_stale

        def project(
            loaded: Tuple[ResourceWorkspaceLoad, Tuple[str, Optional[str], Tuple[str, bytes]], bool],
        ) -> _WorkspaceRaw:
            workspace, (summary_scope_text, resource_scope_text, state_fp), inner_stale = loaded
            summary, resource_data, resource_error = workspace.project()
            observed_defaults = _extract_run_defaults(summary_query, summary["scope"], summary)
            if inner_stale:  # 资源票过期时资源子区不算已读，交给外层按其自身错误重报。
                resource_data, resource_error = None, None
            return (
                summary,
                resource_data,
                workspace.effective,
                resource_error,
                summary_scope_text,
                resource_scope_text,
                state_fp,
                workspace.dropped_token,
                not inner_stale,
                observed_defaults,
            )

        def encode(
            raw: _WorkspaceRaw,
        ) -> CachedValue[_CachedResourceWorkspaceEntry]:
            (
                summary,
                resource_data,
                effective,
                resource_error,
                summary_scope_text,
                resource_scope_text,
                state_fp,
                dropped_token,
                resource_loaded,
                observed_defaults,
            ) = raw
            prefix_bytes, mid_bytes, suffix_bytes = _encode_resource_workspace_template(summary)
            eq_prefix_bytes, eq_suffix_bytes = _encode_effective_query_slices(effective)
            if not resource_loaded:
                resource_data_bytes: Optional[bytes] = None
                view_error: Optional[CachedRejection] = None
                resource_error_bytes: Optional[bytes] = None
                allow_lru = False
            elif resource_error is not None and resource_error.status >= 500:
                resource_data_bytes = None
                view_error = None
                resource_error_bytes = encode_json_bytes(_resource_error(resource_error))
                allow_lru = False
            else:
                resource_data_bytes = encode_json_bytes(resource_data) if resource_data is not None else None
                view_error = CachedRejection.from_exception(resource_error) if resource_error is not None else None
                resource_error_bytes = None
                allow_lru = True
            cached_entry = _CachedResourceWorkspaceEntry(
                prefix_bytes=prefix_bytes,
                mid_bytes=mid_bytes,
                suffix_bytes=suffix_bytes,
                summary_scope_text=summary_scope_text,
                resource_scope_text=resource_scope_text,
                state_fingerprint=state_fp,
                eq_prefix_bytes=eq_prefix_bytes,
                eq_suffix_bytes=eq_suffix_bytes,
                dropped_resource_token=dropped_token,
                resource_loaded=resource_loaded,
                resource_data_bytes=resource_data_bytes,
                resource_view_error=view_error,
                resource_error_bytes=resource_error_bytes,
            )
            store_key: Optional[Tuple[Any, ...]] = None
            if observed_defaults is not None and defaults is None:
                canonical_base_key = _base_query_key(summary_query, defaults=observed_defaults)
                store_key = _decision_cache_key("resource_workspace", probe_version, canonical_base_key, saved_view_key)
            if not allow_lru:
                return CachedValue.wave_only(cached_entry)
            return CachedValue.encoded_bytes(
                cached_entry,
                store_key=store_key,
                run_defaults=observed_defaults if observed_defaults is not None else defaults,
                version_key=probe_version,
            )

        return cache.get_or_compute(
            probe_key,
            slot_budget=PLAN_READ_SLOTS,
            open_snapshot=lambda: candidate_read_snapshot(g.db),
            read_actual_key=lambda _ctx: probe_key,
            load=load,
            project=project,
            encode=encode,
            admit_binding=admit_binding,
        )

    while True:
        defaults = cache.get_run_defaults(probe_version)
        base_key = _base_query_key(summary_query, defaults=defaults)
        probe_key = _decision_cache_key("resource_workspace", probe_version, base_key, saved_view_key)
        entry = _load_entry(probe_key, defaults)

        snapshot = (
            rebind_read_facts_text(
                entry.summary_scope_text,
                entry.state_fingerprint,
                summary_token,
                binding=summary_binding,
            )
            if summary_token is not None
            else None
        )

        effective_resource_token = None if entry.dropped_resource_token else resource_token
        resource_snapshot = None
        resource_error: Optional[WorkbenchCommandRejected] = (
            entry.resource_view_error.to_exception() if entry.resource_view_error is not None else None
        )
        if entry.resource_scope_text is not None:
            if effective_resource_token is not None:
                try:
                    resource_snapshot = rebind_read_facts_text(
                        entry.resource_scope_text,
                        entry.state_fingerprint,
                        effective_resource_token,
                    )
                except WorkbenchCommandRejected as exc:
                    resource_error = exc
            if not entry.resource_loaded and resource_error is None:
                continue
        break

    return _send_resource_workspace_chunks(
        prefix_bytes=entry.prefix_bytes,
        mid_bytes=entry.mid_bytes,
        suffix_bytes=entry.suffix_bytes,
        eq_prefix_bytes=entry.eq_prefix_bytes,
        eq_suffix_bytes=entry.eq_suffix_bytes,
        effective_resource_token=effective_resource_token,
        summary_scope_text=entry.summary_scope_text,
        resource_scope_text=entry.resource_scope_text,
        state_fp=entry.state_fingerprint,
        snapshot=snapshot,
        resource_snapshot=resource_snapshot,
        resource_error=resource_error,
        resource_error_bytes=entry.resource_error_bytes,
        resource_data_bytes=entry.resource_data_bytes,
    )


@api_endpoint
def run_decision_export(run_ref):
    reference(run_ref)
    values = _query(
        _QUERY
        + _FILTERS
        + _RESOURCE_PERIOD_FILTERS
        + (
            "resource_kind",
            "pressure_filter",
            "machine_ref",
            "allocation_state",
            "work_scope",
            "event_side",
            "process_candidate_ref",
            "objective",
            "snapshot_ref",
            "format",
            "section",
            "filter_section",
        )
    )
    fmt, section, token = (
        values.pop("format", None),
        values.pop("section", "overview"),
        values.pop("snapshot_ref", None),
    )
    if (
        fmt not in ("csv", "xlsx")
        or section
        not in (
            "overview",
            "batches",
            "operations",
            "resources",
            "resource-days",
            "preparation",
            "changeovers",
            "recommendation",
            "process",
            "all",
        )
        or fmt == "csv"
        and section == "all"
    ):
        raise WorkbenchCommandRejected("invalid_input", "CSV 可导出单个页签，XLSX 可导出页签或全部比较表。", 422)
    if not token:
        raise WorkbenchCommandRejected("invalid_input", "请刷新方案比较后导出当前资料。", 422)
    binding = resolve_read_snapshot(token)
    with PLAN_READ_SLOTS.slot():
        data, snapshot = read_decision_export(
            g.db,
            run_ref,
            section,
            require_scope=binding.require_scope_fields,
            fmt=fmt,
            bind_snapshot=lambda scope, state: rebind_read_snapshot(scope, state, token, binding=binding),
            **values,
        )
    download = (
        write_decision_xlsx(write_run_decision_export, data, snapshot, section)
        if fmt == "xlsx"
        else write_run_decision_export(data, snapshot, fmt, section)
    )
    response = send_file(
        BytesIO(download.content),
        mimetype=download.mime_type,
        as_attachment=True,
        download_name=download.filename,
        max_age=0,
    )
    response.headers["X-Workbench-Run-Ref"] = run_ref
    response.headers["X-Workbench-Snapshot-Ref"] = snapshot["snapshot_ref"]
    response.headers["X-Workbench-Row-Count"] = str(download.row_count)
    return response


def register_run_decision_routes(bp):
    base = "/api/workbench/v1/scheduling/runs/<run_ref>/decision"
    bp.add_url_rule(base, view_func=run_decision, methods=["GET"])
    bp.add_url_rule(base + "/summary", view_func=run_decision_summary, methods=["GET"])
    bp.add_url_rule(base + "/resource-workspace", view_func=run_decision_resource_workspace, methods=["GET"])
    bp.add_url_rule(base + "/batches", view_func=run_decision_batches, methods=["GET"])
    bp.add_url_rule(base + "/operations", view_func=run_decision_operations, methods=["GET"])
    bp.add_url_rule(base + "/completion-batches", view_func=run_decision_completion_batches, methods=["GET"])
    bp.add_url_rule(base + "/process", view_func=run_decision_process, methods=["GET"])
    bp.add_url_rule(base + "/reference-workspace", view_func=run_decision_reference_workspace, methods=["GET"])
    bp.add_url_rule(base + "/resources", view_func=run_decision_resources, methods=["GET"])
    bp.add_url_rule(base + "/resource-days", view_func=run_decision_resource_days, methods=["GET"])
    bp.add_url_rule(base + "/preparation", view_func=run_decision_preparation, methods=["GET"])
    bp.add_url_rule(base + "/changeovers", view_func=run_decision_changeovers, methods=["GET"])
    bp.add_url_rule(base + "/export", view_func=run_decision_export, methods=["GET"])
