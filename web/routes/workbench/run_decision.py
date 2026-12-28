"""同次候选总览与下载共用一个比较投影。"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Hashable, List, Mapping, Optional, Tuple

from flask import current_app, g, send_file

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_candidate import MAX_RESPONSE_BYTES, reference, reject
from core.models.workbench_terms import DECISION_FILTER_FIELD_LABELS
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
from core.services.workbench.run.decision_session import DecisionLoad, read_run_version
from core.services.workbench.run.decision_source import AdmittedDecisionQuery, admit_decision_query
from core.services.workbench.run.decision_workspace import (
    ReferenceWorkspaceBase,
    load_reference_workspace_base,
    project_reference_workspace_from_base,
)
from core.shared.strict_json import clone_json
from web.api_responses import (
    encode_json_bytes,
    encode_object_with_preencoded_field,
    query_envelope_chunks,
    query_success_bytes,
    query_success_chunks,
)
from web.read_cache import CachedRejection, CachedValue, get_read_cache

from .api_responses import api_endpoint, rejection_payload
from .read_budget import PLAN_READ_SLOTS
from .request_json import single_value_arguments
from .request_params import current_snapshot_time, parse_as_of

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


# summary, resource view, effective query, resource error, defaults
_WorkspaceRaw = Tuple[
    Dict[str, Any],
    Optional[Dict[str, Any]],
    Dict[str, Any],
    Optional[WorkbenchCommandRejected],
    Optional[Tuple[Optional[str], ...]],
]


@dataclass(frozen=True)
class _CachedResourceWorkspaceEntry:
    prefix_bytes: bytes
    suffix_bytes: bytes
    resource_data_bytes: Optional[bytes]
    resource_view_error: Optional[CachedRejection]
    resource_error_bytes: Optional[bytes]

    def encoded_byte_count(self) -> int:
        total = len(self.prefix_bytes) + len(self.suffix_bytes)
        if self.resource_data_bytes is not None:
            total += len(self.resource_data_bytes)
        if self.resource_view_error is not None:
            total += len(self.resource_view_error.message.encode("utf-8"))
            if self.resource_view_error.conflicts_json is not None:
                total += len(self.resource_view_error.conflicts_json.encode("utf-8"))
        if self.resource_error_bytes is not None:
            total += len(self.resource_error_bytes)
        return total


@dataclass(frozen=True)
class _CachedReferenceWorkspaceBase:
    base: ReferenceWorkspaceBase
    gantt_graph_bytes: bytes


def _query(allowed) -> Dict[str, str]:
    return single_value_arguments(allowed, message="比较条件含重复或不支持的项，请重新选择比较范围。", status=422)


def _response_bytes(data_bytes: bytes, as_of: datetime):
    return query_success_bytes(
        data_bytes, as_of, byte_limit=MAX_RESPONSE_BYTES, too_large_code="candidate_capacity_exceeded"
    )


def _base_query_key(
    base: Mapping[str, str],
    *,
    defaults: Optional[Tuple[Optional[str], ...]],
) -> Tuple[Optional[str], ...]:
    raw_mode = base.get("comparison_mode")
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
        base_query.get("comparison_mode") is None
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
    extra_key: Hashable,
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


def _cached_decision_read(
    projection_id: str,
    run_ref: str,
    base_query: Mapping[str, str],
    *,
    run_loader: Callable[..., DecisionLoad],
    parse_extra: Optional[Callable[[AdmittedDecisionQuery], Tuple[Hashable, Any]]] = None,
):
    as_of = current_snapshot_time()
    admitted_query = _admit_base_query(base_query)
    extra_key, parsed = (None, None) if parse_extra is None else parse_extra(admitted_query)
    probe_version, is_terminal = read_run_version(g.db, run_ref)
    if not is_terminal:
        with PLAN_READ_SLOTS.slot():
            # 读快照只包住读取；投影在快照关闭后进行。
            with candidate_read_snapshot(g.db):
                loaded = run_loader(admitted_query, parsed)
            data = loaded.project()
        return _response_bytes(encode_json_bytes(data), as_of)

    cache = get_read_cache(current_app)
    defaults = cache.get_run_defaults(probe_version)
    base_key = _base_query_key(base_query, defaults=defaults)
    probe_key = _decision_cache_key(projection_id, probe_version, base_key, extra_key)

    def load(_ctx: Any) -> DecisionLoad:
        return run_loader(admitted_query, parsed)

    def project(view: DecisionLoad) -> Tuple[Any, Optional[Tuple[Optional[str], ...]]]:
        data = view.project()
        observed_defaults = _extract_run_defaults(base_query, view.scope, data)
        return data, observed_defaults

    def encode(raw: Tuple[Any, Optional[Tuple[Optional[str], ...]]]) -> CachedValue[bytes]:
        data, observed_defaults = raw
        data_bytes = encode_json_bytes(data)
        store_key: Optional[Tuple[Any, ...]] = None
        if observed_defaults is not None and defaults is None:
            canonical_base_key = _base_query_key(base_query, defaults=observed_defaults)
            store_key = _decision_cache_key(projection_id, probe_version, canonical_base_key, extra_key)
        return CachedValue.encoded_bytes(
            data_bytes,
            store_key=store_key,
            run_defaults=observed_defaults if observed_defaults is not None else defaults,
            version_key=probe_version,
        )

    data_bytes: bytes = cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: candidate_read_snapshot(g.db),
        read_actual_key=lambda _ctx: probe_key,
        load=load,
        project=project,
        encode=encode,
    )
    return _response_bytes(data_bytes, as_of)


def _split_query(values: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    base = {key: values[key] for key in _QUERY if key in values}
    rest = {key: val for key, val in values.items() if key not in _QUERY}
    return base, rest


def _read(run_ref: str, projection_id: str, reader):
    reference(run_ref)
    values = _query(_QUERY)
    query = {key: values[key] for key in _QUERY if key in values}
    return _cached_decision_read(
        projection_id,
        run_ref,
        query,
        run_loader=lambda admitted_query, _parsed: reader(g.db, run_ref, admitted_query=admitted_query),
    )


def _detail(run_ref: str, section: str):
    reference(run_ref)
    filter_keys = DECISION_FILTER_FIELD_LABELS[section].keys()
    values = _query((*_QUERY, *filter_keys, "page", "size"))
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
        parse_extra=parse_extra,
        run_loader=lambda admitted_query, parsed: load_decision_details(
            g.db,
            run_ref,
            section,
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
    values = _query(_QUERY + ("completion_filter", "sort", "order", "page", "size"))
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
        parse_extra=parse_extra,
        run_loader=lambda admitted_query, parsed: load_completion_batches(
            g.db,
            run_ref,
            filters=parsed[0],
            page=parsed[1],
            size=parsed[2],
            admitted_query=admitted_query,
        ),
    )


@api_endpoint
def run_decision_process(run_ref):
    reference(run_ref)
    values = _query(_QUERY + ("process_candidate_ref", "objective", "sort", "order", "page", "size"))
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
        parse_extra=parse_extra,
        run_loader=lambda admitted_query, parsed: load_process_details(
            g.db,
            run_ref,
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
    values = _query(_QUERY + filters_allowed + ("page", "size"))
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
        parse_extra=parse_extra,
        run_loader=lambda admitted_query, parsed: load_preparation_details(
            g.db,
            run_ref,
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
    values = _query(_QUERY + filters_allowed + ("page", "size"))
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
        parse_extra=parse_extra,
        run_loader=lambda admitted_query, parsed: load_resource_details(
            g.db,
            run_ref,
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
    as_of = current_snapshot_time()
    values = _query(_QUERY + ("batch_ref",))
    base_query, extra = _split_query(values)
    admitted_query = _admit_base_query(base_query, default_comparison_mode="admission_official")
    admitted_query.require_official_selected("查看排产时的正式计划时间轴需要指定所选方案和正式计划对比基准。")
    batch_ref = extra.get("batch_ref")
    if batch_ref is not None:
        reference(batch_ref)

    probe_version, is_terminal = read_run_version(g.db, run_ref)
    assert admitted_query.selected_candidate_ref is not None
    selected_ref = admitted_query.selected_candidate_ref
    if not is_terminal:
        if probe_version is None:
            reject("entity_not_found", "找不到这次排产，页面没有打开。请到「排产记录」重新选择。", 404)
        if CandidateStore(g.db).candidate_run(selected_ref) != run_ref:
            reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)
        corrupt()

    cache = get_read_cache(current_app)
    ref_base_key = ("reference_workspace_base", probe_version, admitted_query.resource_view)
    cached_entry: Optional[_CachedReferenceWorkspaceBase] = cache.get_cached(ref_base_key)
    if cached_entry is None:
        if CandidateStore(g.db).candidate_run(selected_ref) != run_ref:
            reject("invalid_input", "比较候选属于另一轮排产，请选择本次排产中的方案。", 422)

        def _load_base(_ctx: Any) -> DecisionLoad:
            return load_reference_workspace_base(
                g.db,
                run_ref,
                resource_view=admitted_query.resource_view,
            )

        def _project_base(loaded: DecisionLoad) -> Tuple[ReferenceWorkspaceBase, Dict[str, Any]]:
            return loaded.project()

        def _encode_base(
            raw: Tuple[ReferenceWorkspaceBase, Dict[str, Any]],
        ) -> CachedValue[_CachedReferenceWorkspaceBase]:
            compact_base, raw_gantt_graph = raw
            graph_bytes = encode_json_bytes(raw_gantt_graph)
            payload = _CachedReferenceWorkspaceBase(
                base=compact_base,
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
    data_without_graph = project_reference_workspace_from_base(
        ref_base,
        scope=scope,
        window_bounds=window_bounds,
        selected_ref=selected_ref,
        batch_ref=batch_ref,
    )
    chunks = encode_object_with_preencoded_field(data_without_graph, "gantt_graph", cached_entry.gantt_graph_bytes)
    return query_success_chunks(
        chunks,
        as_of,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
    )


@api_endpoint
def run_decision(run_ref):
    return _read(run_ref, "overview", load_run_decision)


@api_endpoint
def run_decision_summary(run_ref):
    return _read(run_ref, "summary", load_run_decision_summary)


def _resource_error(error):
    return {**rejection_payload(error), "status": error.status}


def _send_resource_workspace_chunks(
    *,
    prefix_bytes: bytes,
    suffix_bytes: bytes,
    as_of: datetime,
    resource_error: Optional[WorkbenchCommandRejected],
    resource_error_bytes: Optional[bytes],
    resource_data_bytes: Optional[bytes],
):
    shared_as_of_text = as_of.isoformat(timespec="seconds")
    if resource_error is not None:
        resource_result_chunks: Tuple[bytes, ...] = (encode_json_bytes(_resource_error(resource_error)),)
    elif resource_error_bytes is not None:
        resource_result_chunks = (resource_error_bytes,)
    elif resource_data_bytes is not None:
        resource_result_chunks = query_envelope_chunks((resource_data_bytes,), shared_as_of_text)
    else:
        resource_result_chunks = (b"null",)

    data_chunks = (prefix_bytes, *resource_result_chunks, suffix_bytes)
    return query_success_chunks(
        data_chunks,
        shared_as_of_text,
        byte_limit=MAX_RESPONSE_BYTES,
        too_large_code="candidate_capacity_exceeded",
    )


def _encode_resource_workspace_slices(summary: Mapping[str, Any], effective: Mapping[str, Any]) -> Tuple[bytes, bytes]:
    """Pre-encode ``summary`` with ``resource_query`` into fixed canonical JSON slices around ``resource_result``."""
    before: List[bytes] = []
    after: List[bytes] = []
    items = {**summary, "resource_query": effective}
    for key, value in sorted(items.items()):
        pair = encode_json_bytes(key) + b":" + encode_json_bytes(value)
        if key < "resource_result":
            before.append(pair)
        else:
            after.append(pair)
    prefix = b"{" + b",".join(before) + (b"," if before else b"") + b'"resource_result":'
    suffix = (b"," + b",".join(after) if after else b"") + b"}"
    return prefix, suffix


@api_endpoint
def run_decision_resource_workspace(run_ref):
    reference(run_ref)
    as_of = current_snapshot_time()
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
    values = _query(_QUERY + fields)
    summary_query = {key: values[key] for key in _QUERY if key in values}
    resource_query = {key: values[key] for key in fields if key in values}

    admitted_summary_query = _admit_base_query(summary_query)
    saved_view, parsed_filters = parse_resource_workspace_query(resource_query)
    probe_version, is_terminal = read_run_version(g.db, run_ref)
    if not is_terminal:
        with PLAN_READ_SLOTS.slot():
            with candidate_read_snapshot(g.db):
                workspace = load_resource_workspace(
                    g.db,
                    run_ref,
                    saved_view=saved_view,
                    admitted_filters=parsed_filters,
                    admitted_query=admitted_summary_query,
                )
            data, resource_data, resource_error = workspace.project()
        prefix_bytes, suffix_bytes = _encode_resource_workspace_slices(data, workspace.effective)
        return _send_resource_workspace_chunks(
            prefix_bytes=prefix_bytes,
            suffix_bytes=suffix_bytes,
            as_of=as_of,
            resource_error=resource_error,
            resource_error_bytes=None,
            resource_data_bytes=encode_json_bytes(resource_data) if resource_data is not None else None,
        )

    cache = get_read_cache(current_app)
    saved_view_key = tuple(sorted(saved_view.items()))
    defaults = cache.get_run_defaults(probe_version)
    base_key = _base_query_key(summary_query, defaults=defaults)
    probe_key = _decision_cache_key("resource_workspace", probe_version, base_key, saved_view_key)

    def load(_ctx: Any) -> ResourceWorkspaceLoad:
        return load_resource_workspace(
            g.db,
            run_ref,
            saved_view=saved_view,
            admitted_filters=parsed_filters,
            admitted_query=admitted_summary_query,
        )

    def project(workspace: ResourceWorkspaceLoad) -> _WorkspaceRaw:
        summary, resource_data, resource_error = workspace.project()
        observed_defaults = _extract_run_defaults(summary_query, summary["scope"], summary)
        return (summary, resource_data, workspace.effective, resource_error, observed_defaults)

    def encode(raw: _WorkspaceRaw) -> CachedValue[_CachedResourceWorkspaceEntry]:
        summary, resource_data, effective, resource_error, observed_defaults = raw
        prefix_bytes, suffix_bytes = _encode_resource_workspace_slices(summary, effective)
        if resource_error is not None and resource_error.status >= 500:
            resource_data_bytes: Optional[bytes] = None
            view_error: Optional[CachedRejection] = None
            resource_error_bytes: Optional[bytes] = encode_json_bytes(_resource_error(resource_error))
            allow_lru = False
        else:
            resource_data_bytes = encode_json_bytes(resource_data) if resource_data is not None else None
            view_error = CachedRejection.from_exception(resource_error) if resource_error is not None else None
            resource_error_bytes = None
            allow_lru = True
        cached_entry = _CachedResourceWorkspaceEntry(
            prefix_bytes=prefix_bytes,
            suffix_bytes=suffix_bytes,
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

    entry: _CachedResourceWorkspaceEntry = cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: candidate_read_snapshot(g.db),
        read_actual_key=lambda _ctx: probe_key,
        load=load,
        project=project,
        encode=encode,
    )
    resource_error = entry.resource_view_error.to_exception() if entry.resource_view_error is not None else None
    return _send_resource_workspace_chunks(
        prefix_bytes=entry.prefix_bytes,
        suffix_bytes=entry.suffix_bytes,
        as_of=as_of,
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
            "as_of",
            "format",
            "section",
            "filter_section",
        )
    )
    fmt, section, raw_as_of = (
        values.pop("format", None),
        values.pop("section", "overview"),
        values.pop("as_of", None),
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
    _, as_of_text = (
        parse_as_of(raw_as_of)
        if raw_as_of is not None
        else (None, current_snapshot_time().isoformat(timespec="seconds"))
    )
    with PLAN_READ_SLOTS.slot():
        data = read_decision_export(
            g.db,
            run_ref,
            section,
            fmt=fmt,
            **values,
        )
    download = write_run_decision_export(data, as_of_text, fmt, section)
    try:
        response = send_file(
            download.stream,
            mimetype=download.mime_type,
            as_attachment=True,
            download_name=download.filename,
            max_age=0,
        )
        response.headers["X-Workbench-Run-Ref"] = run_ref
        response.headers["X-Workbench-As-Of"] = as_of_text
        response.headers["X-Workbench-Row-Count"] = str(download.row_count)
        return response
    except BaseException:
        with suppress(OSError):
            download.stream.close()
        raise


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
