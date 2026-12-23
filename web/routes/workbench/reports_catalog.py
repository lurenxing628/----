"""Four catalog downloads with explicit semantics and snapshot validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

from flask import current_app, g, request

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_report import ReportPage
from core.models.workbench_report_catalog import ReportCatalogScope
from core.services.report.exporters.xlsx import export_execution_review_xlsx
from core.services.workbench import messages
from core.services.workbench.facts.source_revisions import REPORT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.report.catalog import (
    CATALOG_COLUMNS,
    CATALOG_SOURCE_KEYS,
    catalog_export_cohort,
    catalog_facts,
    catalog_workspace,
    export_catalog_xlsx,
    project_catalog_facts,
)
from core.services.workbench.report.columns import DEFAULT_REPORT_TOPIC
from core.services.workbench.report.exports import export_table, metadata
from core.services.workbench.report.facts import WorkbenchReportFacts, project_report_facts
from core.services.workbench.report.queries import report_export_cohort, report_workspace
from core.services.workbench.report.review_projection import project_export_rows
from web.api_responses import encode_json_bytes, query_success_issued_bytes
from web.read_cache import (
    CachedValue,
    OfficialVersionDeliveryCache,
    PrivateRequestAbort,
    get_read_cache,
)

from .api_responses import api_endpoint
from .read_budget import PLAN_READ_SLOTS
from .read_context import DeferredReadSnapshot, page_integer, rebind_read_snapshot
from .report_request import arguments, download_response
from .request_json import single_value_arguments


@dataclass(frozen=True)
class ReportAnalyticsFactsSnapshot:
    """Immutable typed analytics snapshot for bounded snapshot-slot caching."""

    plan: Mapping[str, Any]
    rows: Tuple[Any, ...]
    projections: Tuple[Any, ...]
    resources: Mapping[str, Any]
    resource_directory: Mapping[str, Any]
    choices: Mapping[str, Any]
    export_decision: Any
    fingerprint: str
    revisions: Mapping[str, int]

    def with_scope(self, scope: Any) -> Dict[str, Any]:
        return {
            "plan": self.plan,
            "scope": scope,
            "rows": self.rows,
            "projections": self.projections,
            "resources": self.resources,
            "resource_directory": self.resource_directory,
            "choices": self.choices,
            "export_decision": self.export_decision,
            "fingerprint": self.fingerprint,
            "revisions": self.revisions,
        }


@dataclass(frozen=True)
class OverdueCatalogFactsSnapshot:
    """Immutable typed overdue catalog snapshot for bounded snapshot-slot caching."""

    scope: ReportCatalogScope
    plan: Mapping[str, Any]
    fingerprint: Mapping[str, Any]
    raw: Any
    identities: Mapping[str, Any]
    official_by_batch_ref: Mapping[str, Any]

    def with_scope(self, scope: ReportCatalogScope) -> Dict[str, Any]:
        return {
            "scope": scope,
            "plan": self.plan,
            "fingerprint": self.fingerprint,
            "raw": self.raw,
            "identities": self.identities,
            "official_by_batch_ref": self.official_by_batch_ref,
        }


@dataclass(frozen=True)
class ResourceCatalogFactsSnapshot:
    """Immutable typed utilization/downtime catalog snapshot for bounded snapshot-slot caching."""

    scope: ReportCatalogScope
    plan: Mapping[str, Any]
    fingerprint: Mapping[str, Any]
    projected: Tuple[Any, ...]

    def with_scope(self, scope: ReportCatalogScope) -> Dict[str, Any]:
        return {
            "scope": scope,
            "plan": self.plan,
            "fingerprint": self.fingerprint,
            "projected": self.projected,
        }


ReportCatalogFactsSnapshot = Union[OverdueCatalogFactsSnapshot, ResourceCatalogFactsSnapshot]


def cached_report_facts(
    reader: WorkbenchReportFacts,
    scope,
    snap: DeferredReadSnapshot,
    *,
    include_choices: bool,
) -> Dict[str, Any]:
    """按来源修订与队列维度缓存时间无关的 ``project_report_facts`` 产物，槽外核验当前请求旧票。"""
    cache = get_read_cache(current_app)
    cohort_key = (
        scope.source,
        scope.plan_finish_date_from,
        scope.plan_finish_date_to,
        scope.batch_ref,
        scope.resource_type,
        scope.resource_ref,
        scope.actual_machine_ref,
        scope.actual_operator_ref,
        scope.query.strip().casefold(),
    )
    probe_revs = read_source_revisions(reader.conn, REPORT_SOURCE_KEYS)
    probe_rev_tuple = tuple(probe_revs[key] for key in REPORT_SOURCE_KEYS)
    probe_key = ("report_analytics_facts", probe_rev_tuple, scope.plan_ref, cohort_key, include_choices)

    token = snap.token
    admit_binding: Optional[Callable[[Tuple[str, str]], None]] = None
    if token is not None:

        def _admit_binding(binding_fact: Tuple[str, str]) -> None:
            resolved_plan_ref, fingerprint = binding_fact
            rebind_read_snapshot(
                scope.with_plan_ref(resolved_plan_ref).scope(),
                fingerprint,
                token,
                binding=snap.binding,
            )

        admit_binding = _admit_binding

    def read_actual_key(snapshot) -> Tuple[Any, ...]:
        actual_rev_tuple = tuple(snapshot.revisions[key] for key in REPORT_SOURCE_KEYS)
        return ("report_analytics_facts", actual_rev_tuple, scope.plan_ref, cohort_key, include_choices)

    def load(snapshot, publish_binding: Callable[[Tuple[str, str]], None]):
        def _bind(bound_scope: Dict[str, Any], fingerprint: str) -> None:
            publish_binding((bound_scope["plan_ref"], fingerprint))

        return reader.read(
            snapshot.plan_context,
            scope,
            bind_snapshot=_bind,
            include_choices=include_choices,
            revisions=snapshot.revisions,
        )

    def project(loaded: Dict[str, Any]) -> ReportAnalyticsFactsSnapshot:
        raw = project_report_facts(loaded)
        return ReportAnalyticsFactsSnapshot(
            plan=raw["plan"],
            rows=raw["rows"],
            projections=raw["projections"],
            resources=raw["resources"],
            resource_directory=raw["resource_directory"],
            choices=raw["choices"],
            export_decision=raw["export_decision"],
            fingerprint=raw["fingerprint"],
            revisions=raw["revisions"],
        )

    facts_snapshot: ReportAnalyticsFactsSnapshot = cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: reader.read_snapshot(REPORT_SOURCE_KEYS),
        read_actual_key=read_actual_key,
        load=load,
        project=project,
        encode=CachedValue.structured_snapshot,
        admit_binding=admit_binding,
    )
    resolved_scope = scope.with_plan_ref(facts_snapshot.plan["plan_ref"])
    snap.bind(resolved_scope.scope(), facts_snapshot.fingerprint)
    return facts_snapshot.with_scope(resolved_scope)


def _cached_catalog_facts(
    reader: WorkbenchReportFacts,
    scope: ReportCatalogScope,
    snap: DeferredReadSnapshot,
) -> Dict[str, Any]:
    kind = scope.kind
    source_keys = CATALOG_SOURCE_KEYS[kind]
    cache = get_read_cache(current_app)
    probe_revs = read_source_revisions(reader.conn, source_keys)
    probe_rev_tuple = tuple(probe_revs[key] for key in source_keys)
    window_key = (scope.window_date_from, scope.window_date_to)
    probe_key = ("report_catalog", kind, probe_rev_tuple, scope.plan_ref, window_key)

    token = snap.token
    admit_binding: Optional[Callable[[Tuple[ReportCatalogScope, Dict[str, Any]]], None]] = None
    if token is not None:

        def _admit_binding(binding_fact: Tuple[ReportCatalogScope, Dict[str, Any]]) -> None:
            published_scope, fingerprint = binding_fact
            assert published_scope.plan_ref is not None
            resolved = scope.with_resolved(
                plan_ref=published_scope.plan_ref,
                window_days=published_scope.window_days if scope.window_days is None else None,
            )
            rebind_read_snapshot(resolved.scope(), fingerprint, token, binding=snap.binding)

        admit_binding = _admit_binding

    def read_actual_key(snapshot) -> Tuple[Any, ...]:
        actual_rev_tuple = tuple(snapshot.revisions[key] for key in source_keys)
        return ("report_catalog", kind, actual_rev_tuple, scope.plan_ref, window_key)

    def load(snapshot, publish_binding: Callable[[Tuple[ReportCatalogScope, Dict[str, Any]]], None]):
        def _precheck(partial_scope: Dict[str, Any], fingerprint: Dict[str, Any]) -> None:
            if token is not None:
                try:
                    snap.precheck(partial_scope, fingerprint)
                except WorkbenchCommandRejected as exc:
                    raise PrivateRequestAbort(exc) from None

        def _bind(bound_scope: ReportCatalogScope, fingerprint: Dict[str, Any]) -> None:
            publish_binding((bound_scope, fingerprint))

        return catalog_facts(
            reader,
            snapshot.plan_context,
            scope,
            bind_snapshot=_bind,
            precheck_snapshot=_precheck,
            revisions=snapshot.revisions,
            delivery_cache=OfficialVersionDeliveryCache(cache),
        )

    def project_catalog(loaded: Dict[str, Any]) -> ReportCatalogFactsSnapshot:
        raw = project_catalog_facts(loaded)
        if kind == "overdue":
            return OverdueCatalogFactsSnapshot(
                scope=raw["scope"],
                plan=raw["plan"],
                fingerprint=raw["fingerprint"],
                raw=raw["raw"],
                identities=raw["identities"],
                official_by_batch_ref=raw["official_by_batch_ref"],
            )
        return ResourceCatalogFactsSnapshot(
            scope=raw["scope"],
            plan=raw["plan"],
            fingerprint=raw["fingerprint"],
            projected=raw["projected"],
        )

    cached_snapshot: ReportCatalogFactsSnapshot = cache.get_or_compute(
        probe_key,
        slot_budget=PLAN_READ_SLOTS,
        open_snapshot=lambda: reader.read_snapshot(source_keys),
        read_actual_key=read_actual_key,
        load=load,
        project=project_catalog,
        encode=CachedValue.structured_snapshot,
        admit_binding=admit_binding,
    )
    cached_scope = cached_snapshot.scope
    assert cached_scope.plan_ref is not None
    resolved_scope = scope.with_resolved(
        plan_ref=cached_scope.plan_ref,
        window_days=cached_scope.window_days if scope.window_days is None else None,
    )
    snap.bind(resolved_scope.scope(), cached_snapshot.fingerprint)
    return cached_snapshot.with_scope(resolved_scope)


def _official(export):
    scope, topic, page, token = arguments(export)
    if topic != DEFAULT_REPORT_TOPIC:
        raise WorkbenchCommandRejected(
            "invalid_input", "正式执行复盘只能按工序完成专题看，报表没有变化。请选择工序完成专题后重试。", 400
        )
    if export and request.args.get("format", "xlsx") != "xlsx":
        raise WorkbenchCommandRejected(
            "invalid_input", "正式执行复盘只提供 XLSX，没有开始下载。需要 CSV 请用五个专题的范围导出。", 400
        )
    reader = WorkbenchReportFacts(g.db, current_app.logger)
    snap = DeferredReadSnapshot(token)
    facts = cached_report_facts(reader, scope, snap, include_choices=False)
    if not export:
        data = report_workspace(facts, snap.as_of, topic, page, include_analytics=False)
        return query_success_issued_bytes(
            encode_json_bytes(data),
            snapshot=snap.rebound,
            as_of_text=snap.as_of_text,
            issue_snapshot=snap.issue,
            byte_limit=None,
        )
    data, ordered, decision = report_export_cohort(facts, snap.as_of, topic, page, include_summary=False)
    if decision is None:
        raise WorkbenchCommandRejected(
            "empty_export", "当前范围里没有可导出的正式工序，没有开始下载。请放宽筛选范围后重新点「导出 XLSX」。", 422
        )
    snapshot = snap.export_snapshot()
    selected = project_export_rows(ordered, facts["rows"])
    # 读事务和读额度都已释放：XLSX 只用已读出的结果生成，不再占着读锁。
    file = reader.engine._build_xlsx_export(
        filename="正式执行复盘.xlsx",
        decision=decision,
        build_direct=lambda: export_execution_review_xlsx(selected, summary_rows=metadata(data, snapshot)),
        build_stream=lambda: export_execution_review_xlsx(
            selected, summary_rows=metadata(data, snapshot), write_only=True
        ),
    )
    return download_response(file, snapshot)


def _catalog_page(kind):
    allowed = tuple(key for key, _ in CATALOG_COLUMNS[kind])
    return ReportPage(
        page_integer(request.args.get("page", "1")),
        page_integer(request.args.get("size", "20")),
        request.args.get("sort", allowed[0]),
        request.args.get("direction", "asc"),
        allowed,
    )


def _catalog(kind, export=False):
    if kind == "official-review":
        return _official(export)
    allowed = {
        "source",
        "plan_ref",
        "window_date_from",
        "window_date_to",
        "query",
        "page",
        "size",
        "sort",
        "direction",
        "snapshot_ref",
    }
    if export:
        allowed.add("format")
    single_value_arguments(
        allowed,
        message="这张报表不支持这些筛选条件，当前筛选没有变化；系统没有把计划完工日期当成统计范围。请刷新页面后重新选择。",
    )
    scope = ReportCatalogScope(
        kind,
        **{
            key: request.args[key]
            for key in ("source", "plan_ref", "window_date_from", "window_date_to", "query")
            if key in request.args
        },
    )
    page = _catalog_page(kind)
    token = request.args.get("snapshot_ref")
    if export:
        if not token:
            raise WorkbenchCommandRejected("snapshot_required", messages.STALE, 400)
        format_name = request.args.get("format", "xlsx")
        if format_name not in ("csv", "xlsx"):
            raise WorkbenchCommandRejected("invalid_input", "只能导出 CSV 或 XLSX，没有开始下载。请重新选择格式。", 400)
    snap = DeferredReadSnapshot(token)
    reader = WorkbenchReportFacts(g.db, current_app.logger)
    facts = _cached_catalog_facts(reader, scope, snap)
    if export:
        data, ordered, selected, decision = catalog_export_cohort(
            facts, page, as_of=snap.as_of, include_sources=format_name == "xlsx"
        )
        snapshot = snap.export_snapshot()
        # 读事务和读额度都已释放：文件只用已读出的结果生成。
        file = (
            export_catalog_xlsx(reader, data, ordered, selected, snapshot, decision)
            if format_name == "xlsx"
            else export_table(reader.engine, data, ordered, snapshot, format_name, decision)
        )
        return download_response(file, snapshot)
    data = catalog_workspace(facts, page, as_of=snap.as_of)
    data["exports"] = {
        "url": "/api/workbench/v1/reports/" + kind + "/export",
        "formats": ["csv", "xlsx"],
        "scope": "all_filtered_rows",
    }
    return query_success_issued_bytes(
        encode_json_bytes(data),
        snapshot=snap.rebound,
        as_of_text=snap.as_of_text,
        issue_snapshot=snap.issue,
        byte_limit=None,
    )


@api_endpoint
def report_catalog(kind):
    return _catalog(kind)


@api_endpoint
def report_catalog_export(kind):
    return _catalog(kind, True)


def register_report_catalog_routes(bp):
    bp.add_url_rule("/api/workbench/v1/reports/<kind>", view_func=report_catalog, methods=["GET"])
    bp.add_url_rule("/api/workbench/v1/reports/<kind>/export", view_func=report_catalog_export, methods=["GET"])
