"""Calibration facets and versioned chassis evaluation with stateless source-stamp validation."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple

from flask import current_app, g, request

from core.models.workbench_calibration import DUPLICATE_FILTER_MESSAGE, CalibrationQuery
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.calibration.service import WorkbenchCalibrationService, filtered_suggestions
from core.services.workbench.calibration.table import facet_data, validate_facet
from core.services.workbench.calibration.template_lineage_calibration import (
    CalibrationEvaluation,
    CalibrationStateAccumulator,
)
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS, read_source_revisions
from core.shared.key_sets import keys_conform
from core.shared.strict_json import load_strict_json
from web.api_responses import query_success
from web.read_cache import CachedValue, get_read_cache

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .request_json import rejecter, single_value_arguments
from .request_params import current_snapshot_time, page_integer, verify_source_stamp


@dataclass(frozen=True)
class CalibrationEvaluatedChassis:
    """单一前置范围版本底盘：不可变紧凑校准建议记录，供列表、列筛选与导出第一阶段共享。"""

    revisions: Mapping[str, int]
    evaluation: CalibrationEvaluation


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


def read_calibration_evaluated(
    query: CalibrationQuery,
    *,
    as_of: datetime,
    expected_stamp: Optional[str] = None,
) -> CalibrationEvaluatedChassis:
    """槽外读取单一前置范围校准底盘并按需核对 ``source_stamp``；常规样本自动复用无时间基础键，未来样本不占槽。"""
    probe_revs = read_source_revisions(g.db, CALIBRATION_SOURCE_KEYS)
    if expected_stamp is not None:
        verify_source_stamp(probe_revs, CALIBRATION_SOURCE_KEYS, expected_stamp)

    cache = get_read_cache(current_app)
    service = WorkbenchCalibrationService(g.db)
    probe_key = _calibration_base_key(probe_revs, query)

    def _valid_for_as_of(chassis: CalibrationEvaluatedChassis) -> bool:
        max_cf = chassis.evaluation.max_confirmed_finish
        return max_cf is None or max_cf <= as_of

    @contextmanager
    def open_snapshot():
        with service.read_snapshot():
            yield read_source_revisions(service.conn, CALIBRATION_SOURCE_KEYS)

    def read_actual_key(revs: Dict[str, int]) -> Tuple[Any, ...]:
        if expected_stamp is not None:
            verify_source_stamp(revs, CALIBRATION_SOURCE_KEYS, expected_stamp)
        return _calibration_base_key(revs, query)

    def load(revs: Dict[str, int]) -> Tuple[Dict[str, int], CalibrationStateAccumulator]:
        return revs, service.read(query, as_of=as_of)

    def project(
        loaded: Tuple[Dict[str, int], CalibrationStateAccumulator],
    ) -> CalibrationEvaluatedChassis:
        revs, accumulated = loaded
        evaluation = accumulated.finalize()
        return CalibrationEvaluatedChassis(revisions=MappingProxyType(dict(revs)), evaluation=evaluation)

    def encode(chassis: CalibrationEvaluatedChassis) -> CachedValue[CalibrationEvaluatedChassis]:
        if _valid_for_as_of(chassis):
            return CachedValue.structured_snapshot(chassis)
        return CachedValue.wave_only(chassis)

    return cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=open_snapshot,
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=encode,
        accept_hit=_valid_for_as_of,
    )


def _facet_arguments(column, *, selection):
    single_value_arguments(
        {"scope", "query", "page", "size"},
        message="列筛选的查询条件有重复或不支持的项，筛选没有变化。请刷新页面后重新打开列筛选。",
    )
    scope = load_strict_json(
        request.args.get("scope", "{}"),
        on_malformed=rejecter("列筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
        on_duplicate=rejecter(DUPLICATE_FILTER_MESSAGE),
    )
    if not keys_conform(scope, (), ("query", "part_ref", "source", "status", "deviation", "column_filters")):
        raise WorkbenchCommandRejected(
            "invalid_input", "列筛选里有不支持的列，筛选没有变化。请刷新页面后重新打开列筛选。", 400
        )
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
        raise WorkbenchCommandRejected(
            "invalid_input", "「全选当前筛选」不分页，这次没有翻页。请直接点「全选当前筛选」。", 400
        )
    return query, search, number, size


@api_endpoint
def calibration_facets(column, selection=False):
    query, search, number, size = _facet_arguments(column, selection=selection)
    as_of = current_snapshot_time()
    chassis = read_calibration_evaluated(query, as_of=as_of)
    rows = filtered_suggestions(chassis.evaluation.rows, query)
    data = facet_data(rows, column, search, number, size, selection=selection)
    return query_success(data, as_of)


def register_calibration_table_routes(bp):
    bp.add_url_rule("/api/workbench/v1/calibration/facets/<column>", view_func=calibration_facets, methods=["GET"])
    bp.add_url_rule(
        "/api/workbench/v1/calibration/facet-selection/<column>",
        endpoint="calibration_facet_selection",
        view_func=calibration_facets,
        defaults={"selection": True},
        methods=["GET"],
    )
