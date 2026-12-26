"""Current report facts, with current-official identity guards."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import AbstractSet, Dict, Mapping, Optional

from core.models.content import content_text
from core.models.resource_identity import resource_display_label
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_execution import ProductionReport
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS, MAX_WINDOW_REPORTS
from core.services.execution.ledger_reader import ReportEventLimit, unvoided_report_count
from core.services.execution.projection import active_report_dto
from core.services.report.date_range_limits import ensure_report_date_range_within_limit
from core.services.report.plan_labels import operation_label
from core.services.report.report_engine import ReportEngine
from core.services.workbench.execution.ledger import ExecutionLedgerService, LedgerWindow
from core.services.workbench.facts.source_revisions import REPORT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.projection import project_plan
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from core.shared.local_datetime import plan_finish_bounds_us
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from data.repositories.workbench_report_facts_repo import WorkbenchReportFactsRepository

from .compact_facts import compact_report_chassis
from .exports import ensure_export_size
from .review_records import build_resource_directory, choice_directory


def require_current_official(plan):
    if not plan["is_current_official"]:
        raise WorkbenchCommandRejected("plan_not_current_official", "请选择当前正式计划后重新分析。")


@dataclass(frozen=True)
class ReportReadSnapshot:
    plan_context: PlanReadContext
    revisions: Dict[str, int]


class WorkbenchReportFacts:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.repo = WorkbenchReportFactsRepository(conn, logger)
        self.execution_repo = WorkbenchExecutionRepository(conn)
        self.plans = WorkbenchPlanQueryService(conn, logger)
        self.engine = ReportEngine(conn, logger)

    @contextmanager
    def read_snapshot(self, source_keys=REPORT_SOURCE_KEYS):
        with self.plans.read_snapshot() as plan_context:
            yield ReportReadSnapshot(plan_context, read_source_revisions(self.conn, source_keys))

    def selected_plan_metadata(self, plan_context: PlanReadContext, plan_ref: Optional[str]):
        """The selected plan (the latest official one when ``plan_ref`` is None), still unjudged: the caller checks
        ``require_current_official`` only after its snapshot binds, so an old snapshot reports stale first."""
        if plan_ref is None:
            history = plan_context.repo.latest_history_row()
            if history is None:
                raise WorkbenchCommandRejected("plan_unavailable", "当前没有正式计划，不能生成现场分析。")
            plan_ref = history["plan_ref"]
        entry, _ = plan_context.selected(plan_ref)
        return project_plan(entry, plan_ref), entry

    @staticmethod
    def _resource_maps(plan_context: PlanReadContext, rows):
        # 设备、人员、批次编号都经外键指向资料主表，主表各写入口拒绝空白编号；只有未分配的设备人员是 None。
        maps = {}
        for kind, column in (("machine", "machine_id"), ("operator", "operator_id"), ("batch", "batch_id")):
            keys = {row[column] for row in rows if row[column] is not None}
            # 按编号排序：筛选选项按名称稳定排序，同名资源的先后取这里的顺序。
            identities = plan_context.active_map(kind, sorted(keys))
            if set(identities) != keys:
                raise WorkbenchCommandRejected(
                    "identity_missing",
                    "有批次或实际用到的设备人员在资料里查不到编号，请到资料总览核对后重试。",
                )
            # 批次按编号显示；设备、人员按计划行带出的编号与现用名称显示。
            labels = (
                {key: key for key in keys}
                if kind == "batch"
                else {
                    row[column]: resource_display_label(row[column], row[kind + "_name"])
                    for row in rows
                    if row[column] is not None
                }
            )
            maps[kind] = {
                key: {"ref": identity.ref, "business_code": key, "label": labels[key]}
                for key, identity in identities.items()
            }
        return maps

    def _prefilter_rows(self, all_rows, scope, resource_identity):
        """在调台账前按搜索词与关联资源前置收窄工序集（与 ``_scope_operation`` 口径完全一致）。"""
        rows = all_rows
        needle = scope.query.strip().casefold()
        if needle:
            rows = [row for row in rows if needle in f"{row['batch_id']} {operation_label(row)}".casefold()]
        if scope.resource_ref:
            non_external = [row for row in rows if row["source"] != "external"]
            kind = scope.resource_type
            column = kind + "_id"
            expected_key = None if scope.resource_ref == "unassigned" else resource_identity.entity_key
            unmatched_ops = [row["operation_ref"] for row in non_external if row[column] != expected_key]
            actual_hits = (
                self.repo.operations_with_actual_resource(kind, scope.resource_ref, unmatched_ops)
                if unmatched_ops
                else set()
            )
            rows = [row for row in non_external if row[column] == expected_key or row["operation_ref"] in actual_hits]
        return rows

    def read(
        self,
        plan_context: PlanReadContext,
        scope,
        *,
        bind_snapshot,
        include_choices: bool,
        revisions: Dict[str, int],
        include_history: bool = False,
        check_records_export_limit: bool = False,
        operation_ref=None,
    ):
        """读事务内：续绑快照、核对范围、读对照工序的计划基准行、有界装载原始报工，并读出它们用到的资源身份。

        分析范围是当前正式计划 V 的对照工序（见 ``WorkbenchReportFactsRepository``）：计划起止、计划资源和完工偏差
        都按每道工序在 V 及以前最新一次计划安排，重排沿用实际和批次整批结案退出都不抹掉原计划基准。

        台账投影和筛选选项组装都不查库，留给读事务外的 ``project_report_facts``。"""
        plan, resolution = self.selected_plan_metadata(plan_context, scope.plan_ref)
        scope = scope.with_plan_ref(plan["plan_ref"])
        version = resolution.version
        ledger_reader = ExecutionLedgerService(self.conn, current_plan_provider=None)
        with ledger_reader.read_snapshot(plan_catalog=plan_context.catalog) as ledger_scope:
            # 正式计划、批次工序与报工台账各表的写入均由触发器推进 REPORT_SOURCE_KEYS 中的来源修订：指纹只绑计划编号与来源修订。
            fingerprint = content_text(
                {
                    "plan_ref": scope.plan_ref,
                    "revisions": revisions,
                }
            )
            # 续绑核对在前：旧票换了计划版本或改了范围一律先报数据已更新；再核对选的是不是当前正式计划，
            # 再拦手填超过 62 天的完工日、核对筛选记录，都在读明细之前。
            bind_snapshot(scope.scope(), fingerprint)
            require_current_official(plan)
            if scope.finish_days is not None:
                ensure_report_date_range_within_limit(*scope.finish_days)
            batch = plan_context.entity_by_ref(scope.batch_ref) if scope.batch_ref else None
            if scope.batch_ref and (batch is None or batch.kind != "batch" or not batch.active):
                raise WorkbenchCommandRejected("entity_not_found", "筛选记录已失效或类型不符，请重新选择。", 404)
            # 带日期、批次或实际资源钻取筛选时，选项目录按整个分析范围列出，要读出整个范围实际用到的全部设备人员。
            plan_wide_choices = include_choices and (
                scope.finish_days is not None
                or scope.batch_ref is not None
                or scope.actual_machine_ref is not None
                or scope.actual_operator_ref is not None
            )
            resource_identity = None
            if scope.resource_ref and scope.resource_ref != "unassigned":
                resource_identity = plan_context.entity_by_ref(scope.resource_ref)
                if (
                    resource_identity is None
                    or resource_identity.kind != scope.resource_type
                    or not resource_identity.active
                ):
                    raise WorkbenchCommandRejected("entity_not_found", "筛选记录已失效或类型不符，请重新选择。", 404)
            for kind, ref in (("machine", scope.actual_machine_ref), ("operator", scope.actual_operator_ref)):
                if ref and ref != "unassigned":
                    actual_identity = plan_context.entity_by_ref(ref)
                    if actual_identity is None or actual_identity.kind != kind:
                        raise WorkbenchCommandRejected(
                            "entity_not_found", "筛选记录已失效或类型不符，请重新选择。", 404
                        )
            # 读整个分析范围的几次读取（整窗明细、整范围的选项目录）共用这里算一次的已结案退出 V 的批次；
            # 单批次不取整范围选项目录（如按批次导出 CSV）时把批次条件直接下推，单道工序详情不碰整个范围则不算它。
            batch_id = batch.entity_key if batch else None
            closed_out = (
                self.repo.closed_out_batch_ids(version, batch_id=None if plan_wide_choices else batch_id)
                if operation_ref is None
                else None
            )
            finish_bounds_us = None if scope.finish_days is None else plan_finish_bounds_us(*scope.finish_days)
            if operation_ref is None:
                all_rows = self.repo.plan_rows(
                    version,
                    closed_out,
                    finish_bounds_us=finish_bounds_us,
                    batch_id=batch_id,
                    limit=MAX_WINDOW_OPERATIONS + 1,
                    actual_machine_ref=scope.actual_machine_ref,
                    actual_operator_ref=scope.actual_operator_ref,
                )
                if len(all_rows) > MAX_WINDOW_OPERATIONS:
                    raise WorkbenchCommandRejected(
                        "query_too_large",
                        "这个范围的正式计划工序太多，一次读不完。请缩小计划完工日期范围后重试。",
                        413,
                    )
                rows = (
                    self._prefilter_rows(all_rows, scope, resource_identity)
                    if scope.query.strip() or scope.resource_ref
                    else all_rows
                )
            else:
                # 单道工序详情只读这一道（仍受日期、批次筛选），不被整个范围的工序数和报工数拦下。
                all_rows = self.repo.operation_plan_rows(
                    version, operation_ref, finish_bounds_us=finish_bounds_us, batch_id=batch_id
                )
                rows = all_rows
            # 台账分块装载时按报工事件预算把关：超出即拒，剩下的分块不再读、什么也不投影。
            event_limit = ReportEventLimit(
                MAX_WINDOW_REPORTS,
                "这个范围里的报工和更正记录太多，一次读不完。请缩小计划完工日期范围后重试。",
                effective_reports=False,
            )
            narrowed = len(rows) < len(all_rows)
            if narrowed:
                total_events = self.repo.report_event_count(
                    [row["operation_ref"] for row in all_rows], include_history=include_history
                )
                if total_events > MAX_WINDOW_REPORTS:
                    raise WorkbenchCommandRejected("query_too_large", event_limit.message, 413)
            if plan_wide_choices or (include_choices and narrowed):
                facts = ledger_reader.load(
                    ledger_scope,
                    [row["operation_ref"] for row in rows],
                    include_history=include_history,
                    event_limit=event_limit,
                )
                choice_source = self.repo.plan_resource_keys(version, closed_out) if plan_wide_choices else all_rows
                choice_resources = self._resource_maps(plan_context, choice_source)
                resources = choice_resources
                actual_refs = self.repo.actual_resource_refs(version, closed_out)
                window = LedgerWindow(facts, include_history, ledger_reader.resources(ledger_scope, actual_refs))
            else:
                window = ledger_reader.workspace_window(
                    ledger_scope,
                    [row["operation_ref"] for row in rows],
                    include_history=include_history,
                    event_limit=event_limit,
                )
                resources = self._resource_maps(plan_context, rows)
                choice_resources = resources if include_choices else None
            # 报工记录导出没有搜索、关注项和资源钻取这些后置筛选时，导出行正好是装载出的每条有效报工：
            # 在投影前按它的条数判导出上限。有后置筛选时导出行更少，由导出按筛出的行数判。
            export_row_count = None
            if (
                check_records_export_limit
                and not scope.query.strip()
                and scope.focus == "all"
                and not scope.resource_ref
                and not scope.actual_machine_ref
                and not scope.actual_operator_ref
            ):
                export_row_count = ensure_export_size(unvoided_report_count(window.facts))
        return {
            "plan": plan,
            "scope": scope,
            "rows": rows,
            "window": window,
            "resources": resources,
            "choice_resources": choice_resources,
            "export_row_count": export_row_count,
            "fingerprint": fingerprint,
            "revisions": dict(revisions),
        }

    def load_page_reports(
        self,
        report_refs: AbstractSet[str],
        *,
        expected_revisions: Mapping[str, int],
    ) -> Optional[Dict[str, ProductionReport]]:
        """按当前页命中的 report_ref 主键集合窄读有效报工全文，并核验来源修订未推进以防跨快照撕裂。"""
        with self.read_snapshot() as snapshot:
            if snapshot.revisions != expected_revisions:
                return None
            rows = self.execution_repo.active_reports_by_refs(report_refs)
        return {row["report_ref"]: active_report_dto(row) for row in rows}


def project_report_facts(read):
    """读事务外（仍占读额度）：把 ``WorkbenchReportFacts.read`` 装好的报工投影成紧凑台账视图，一次建好资源目录（需要筛选选项时附带批次选项）；不再查库。"""
    ledger = read["window"].project()
    choice_resources = read["choice_resources"]
    if choice_resources is not None:
        choices = choice_directory(choice_resources, ledger["resources"])
        directory = choices
    else:
        choices = {}
        directory = build_resource_directory(read["resources"], ledger["resources"])
    rows, projections = compact_report_chassis(
        read["rows"],
        ledger["projections"],
        include_full_records=read["window"].include_history,
    )
    return {
        "plan": read["plan"],
        "scope": read["scope"],
        "rows": rows,
        "projections": projections,
        "resources": read["resources"],
        "resource_directory": directory,
        "choices": choices,
        "export_row_count": read["export_row_count"],
        "fingerprint": read["fingerprint"],
        "revisions": MappingProxyType(read["revisions"]),
    }
