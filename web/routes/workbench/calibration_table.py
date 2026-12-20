"""Calibration facets bind all toolbar filters and every other column to one snapshot."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.models.content import content_text
from core.models.workbench_calibration import DUPLICATE_FILTER_MESSAGE, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from core.services.workbench.calibration.facts import CalibrationRows, evaluate_calibration
from core.services.workbench.calibration.service import WorkbenchCalibrationService, filtered_suggestions
from core.services.workbench.calibration.table import cells, facet_data, validate_facet
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS, read_source_revisions
from core.shared.key_sets import keys_conform
from core.shared.strict_json import load_strict_json
from web.api_responses import query_success
from web.read_cache import CachedValue, PrivateRequestAbort, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import (
    ReadBinding,
    current_snapshot_time,
    fact_value,
    issue_read_facts,
    page_integer,
    rebind_read_facts_text,
    resolve_read_snapshot,
)
from .request_json import rejecter, single_value_arguments


@dataclass(frozen=True)
class CalibrationEvaluatedChassis:
    """单一前置范围版本底盘：不可变已评估校准结果与预计算单元格，供列表、列筛选与导出第一阶段共享。"""

    revisions: Dict[str, int]
    content_fp: Tuple[str, bytes]
    facts: Dict[str, Any]
    cells_by_ref: Mapping[str, Mapping[str, Any]]
    max_confirmed_finish: Optional[datetime]


def _calibration_rev_tuple(revisions: Mapping[str, int]) -> Tuple[int, ...]:
    return tuple(revisions[key] for key in CALIBRATION_SOURCE_KEYS)


def _calibration_base_key(revisions: Mapping[str, int], query: CalibrationQuery) -> Tuple[Any, ...]:
    return (
        "calibration_evaluated",
        _calibration_rev_tuple(revisions),
        query.part_ref,
        query.source,
        query.query.strip().casefold(),
    )


def _calibration_timed_key(
    revisions: Mapping[str, int], query: CalibrationQuery, as_of_text: str
) -> Tuple[Any, ...]:
    return (
        "calibration_evaluated_at",
        _calibration_rev_tuple(revisions),
        query.part_ref,
        query.source,
        query.query.strip().casefold(),
        as_of_text,
    )


def _max_instance_finish(rows: CalibrationRows) -> Optional[datetime]:
    latest: Optional[datetime] = None
    for inst in rows.instances:
        raw_end = inst["max_actual_end"]
        if raw_end is not None:
            dt = datetime.fromisoformat(raw_end)
            if latest is None or dt > latest:
                latest = dt
    return latest


def _build_evaluated_chassis(
    revisions: Dict[str, int],
    content_fp: Tuple[str, bytes],
    rows: CalibrationRows,
    *,
    eval_as_of: datetime,
) -> CalibrationEvaluatedChassis:
    facts = evaluate_calibration(rows, as_of=eval_as_of)
    max_cf: Optional[datetime] = None
    for sample in facts["samples_by_ref"].values():
        raw_cf = sample["confirmed_finish"]
        if raw_cf is not None:
            dt = datetime.fromisoformat(raw_cf)
            if max_cf is None or dt > max_cf:
                max_cf = dt
    cells_by_ref = MappingProxyType(
        {row["suggestion_ref"]: MappingProxyType(cells(row)) for row in facts["rows"]}
    )
    return CalibrationEvaluatedChassis(
        revisions=revisions,
        content_fp=content_fp,
        facts=facts,
        cells_by_ref=cells_by_ref,
        max_confirmed_finish=max_cf,
    )


def _compute_calibration_chassis(
    service: WorkbenchCalibrationService,
    query: CalibrationQuery,
    *,
    probe_revs: Dict[str, int],
    as_of: datetime,
    timed: bool,
    binding: Optional[ReadBinding],
) -> CalibrationEvaluatedChassis:
    cache = get_read_cache(current_app)
    as_of_text = as_of.isoformat(timespec="seconds")
    make_key = (
        (lambda revs: _calibration_timed_key(revs, query, as_of_text))
        if timed
        else (lambda revs: _calibration_base_key(revs, query))
    )
    probe_key = make_key(probe_revs)

    admit_binding: Optional[Callable[[Tuple[str, bytes]], None]] = None
    if binding is not None:
        req_binding = binding

        def _admit_binding(content_fp: Tuple[str, bytes]) -> None:
            if req_binding.fingerprint != content_fp:
                raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

        admit_binding = _admit_binding

    @contextmanager
    def open_snapshot():
        with service.read_snapshot():
            yield service.source_content()

    def read_actual_key(content: Dict[str, Any]) -> Tuple[Any, ...]:
        return make_key(content["revisions"])

    def load(
        content: Dict[str, Any],
        publish_binding: Callable[[Tuple[str, bytes]], None],
    ) -> Tuple[Dict[str, int], Tuple[str, bytes], CalibrationRows]:
        revs = content["revisions"]
        content_fp = fact_value(content)
        publish_binding(content_fp)
        if binding is not None and binding.fingerprint != content_fp:
            raise PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", messages.STALE))
        return revs, content_fp, service.read(query)

    def project(
        loaded: Tuple[Dict[str, int], Tuple[str, bytes], CalibrationRows],
    ) -> CalibrationEvaluatedChassis:
        revs, content_fp, rows = loaded
        if timed:
            eval_as_of = as_of
        else:
            max_end = _max_instance_finish(rows)
            eval_as_of = max_end if (max_end is not None and max_end > as_of) else as_of
        return _build_evaluated_chassis(revs, content_fp, rows, eval_as_of=eval_as_of)

    return cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=open_snapshot,
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=CachedValue,
        admit_binding=admit_binding,
    )


def read_calibration_evaluated(
    query: CalibrationQuery,
    *,
    as_of: datetime,
    token: Optional[str],
    binding: Optional[ReadBinding],
    scope_dict: Mapping[str, Any],
) -> Tuple[CalibrationEvaluatedChassis, Optional[Dict[str, str]]]:
    """槽外读取单一前置范围校准底盘并完成旧票核验；当样本存在 ``confirmed_finish > as_of`` 时自动切至绑定 ``as_of`` 键。"""
    scope_text = content_text(scope_dict)
    if binding is not None and binding.scope != scope_text:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    probe_revs = read_source_revisions(g.db, CALIBRATION_SOURCE_KEYS)
    if binding is not None and binding.fingerprint != fact_value({"revisions": probe_revs}):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)

    service = WorkbenchCalibrationService(g.db)
    chassis = _compute_calibration_chassis(
        service, query, probe_revs=probe_revs, as_of=as_of, timed=False, binding=binding
    )
    if chassis.max_confirmed_finish is not None and chassis.max_confirmed_finish > as_of:
        chassis = _compute_calibration_chassis(
            service, query, probe_revs=chassis.revisions, as_of=as_of, timed=True, binding=binding
        )
    snapshot = (
        rebind_read_facts_text(scope_text, chassis.content_fp, token, binding=binding)
        if token is not None
        else None
    )
    return chassis, snapshot


def _facet_arguments(column, *, selection):
    single_value_arguments({"scope", "query", "page", "size", "snapshot_ref"},
                           message="列筛选的查询条件有重复或不支持的项，筛选没有变化。请刷新页面后重新打开列筛选。")
    scope = load_strict_json(
        request.args.get("scope", "{}"),
        on_malformed=rejecter("列筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
        on_duplicate=rejecter(DUPLICATE_FILTER_MESSAGE),
    )
    if not keys_conform(scope, (), ("query", "part_ref", "source", "status", "deviation", "column_filters")):
        raise WorkbenchCommandRejected("invalid_input", "列筛选里有不支持的列，筛选没有变化。请刷新页面后重新打开列筛选。", 400)
    query = CalibrationQuery(**scope)
    if column in query.column_filters:
        query = replace(
            query,
            column_filters={key: value for key, value in query.column_filters.items() if key != column},
        )
    search = request.args.get("query", "")
    number = page_integer(request.args.get("page", "1"), max_digits=7)
    size = page_integer(request.args.get("size", "100"), max_digits=7)
    validate_facet(column, search, number, size)
    if selection and number != 1:
        raise WorkbenchCommandRejected("invalid_input", "「全选当前筛选」不分页，这次没有翻页。请直接点「全选当前筛选」。", 400)
    token = request.args.get("snapshot_ref")
    if (selection or number > 1) and not token:
        raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
    return query, search, number, size, token


@api_endpoint
def calibration_facets(column, selection=False):
    query, search, number, size, token = _facet_arguments(column, selection=selection)
    binding = resolve_read_snapshot(token) if token is not None else None
    effective_as_of = binding.as_of_time if binding is not None else current_snapshot_time()
    bound = {"kind": "calibration_table_facets", "scope": query.scope(), "column": column, "query": search, "size": size}
    chassis, snapshot = read_calibration_evaluated(
        query,
        as_of=effective_as_of,
        token=token,
        binding=binding,
        scope_dict=bound,
    )
    rows = filtered_suggestions(chassis.facts["rows"], query, cell_cache=chassis.cells_by_ref)
    data = facet_data(rows, column, search, number, size, selection=selection, cell_cache=chassis.cells_by_ref)
    if snapshot is None:
        snapshot = issue_read_facts(bound, chassis.content_fp, as_of=effective_as_of)
    return query_success(data, snapshot)


def register_calibration_table_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calibration/facets/<column>", view_func=calibration_facets, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/calibration/facet-selection/<column>",
        endpoint="calibration_facet_selection",
        view_func=calibration_facets,
        defaults={"selection": True},
        methods=["GET"],
    )
