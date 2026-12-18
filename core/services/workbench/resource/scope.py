"""Explicit per-snapshot read scope for workbench resource queries."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES
from core.models.workbench_resource_table_query import toolbar_scope
from core.services.workbench.facts.source_revisions import read_resource_source_revisions
from core.services.workbench.facts.table_columns import sql_order
from core.shared.pagination import page_count
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository

from .calendar_summary import ResourceCalendarReading, read_resource_calendar, resource_calendar_summary
from .metrics import WorkbenchResourceMetricsService
from .projection import project_resource
from .readiness import process_readiness, resource_readiness
from .table_facts import ResourceTableFacts, capture_index_facts, capture_page_facts
from .table_states import resource_table_states

if TYPE_CHECKING:
    from .queries import WorkbenchResourceQueryService


@dataclass(frozen=True)
class ResourceReadRecord:
    identity: WorkbenchEntityIdentity
    entity: dict
    state: dict


@dataclass(frozen=True)
class ResourceSummaryFacts:
    """资源汇总在读快照里读出的事实：各类计数与指标、工艺确认汇总，以及资源日历周汇总的原始事实。"""

    counts: Dict[str, Any]
    metrics: Dict[str, Any]
    process: Dict[str, Any]
    calendar: ResourceCalendarReading


def project_resource_summary(facts: ResourceSummaryFacts) -> Dict[str, Any]:
    """读快照关闭后算资源日历周汇总与静态资料就绪度，不再查库。"""
    calendar = resource_calendar_summary(facts.calendar)
    return {
        "counts": facts.counts,
        "metrics": facts.metrics,
        "calendar": calendar,
        "readiness": resource_readiness(facts.counts, facts.metrics, calendar, facts.process),
    }


@dataclass
class ResourceFactScope:
    reader: WorkbenchResourceQueryService
    metrics: WorkbenchResourceMetricsService
    capture_fingerprint: bool = True
    table_facts_by_scope: Dict[Any, ResourceTableFacts] = field(default_factory=dict)
    table_indexes: Dict[Any, Any] = field(default_factory=dict)
    revisions: Optional[Dict[str, int]] = None

    @property
    def conn(self):
        return self.reader.conn

    @property
    def kind(self) -> str:
        return self.reader.kind

    @property
    def logger(self):
        return self.reader.logger

    @property
    def repo(self):
        return self.reader.repo

    def state_fingerprint(self) -> Dict[str, int]:
        if self.revisions is None:
            self.revisions = read_resource_source_revisions(self.conn, self.kind)
        return self.revisions

    def summary_facts(self, as_of: datetime) -> ResourceSummaryFacts:
        """读快照里只读汇总要用的计数、指标与日历原始行；日历投影交给读快照外的 ``project_resource_summary``。"""
        status_counts = {
            kind: self.repo.status_counts(ResourcePageRequest(kind))
            for kind in PUBLIC_STATUS_VALUES
        }
        metrics = self.metrics.summary_metrics(status_counts)
        counts = {
            **self.repo.summary(),
            **{kind: item["total"] for kind, item in status_counts.items()},
            "op_type": len(self.metrics.records["op_type"]),
            "internal_op_types": metrics["groups"]["internal_op_type"]["counts"]["total"],
            "external_op_types": metrics["groups"]["external_op_type"]["counts"]["total"],
        }
        return ResourceSummaryFacts(
            counts,
            metrics,
            process_readiness(self.conn, counts["part"], self.logger),
            read_resource_calendar(self.conn, self.logger, as_of=as_of),
        )

    def detail(self, ref) -> ResourceReadRecord:
        identity, state = self.reader.record_state(ref)
        availability = self.metrics.availability(identity.entity_key) if self.kind == "op_type" else None
        entity = project_resource(self.kind, identity, state, availability=availability)
        return ResourceReadRecord(identity, entity, state)

    def page(self, query):
        """所有涉及的列都有 SQL 键就在 SQL 里分页，否则在格子索引里筛选、排序；计数都走 SQL，工种的能力计数例外。"""
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        order = sql_order(query)
        keys = None
        if order is None:
            index = self.table_index(query)
            keys = index.matching_keys(query)
            offset = (query.number - 1) * query.size
            rows = [index.rows[code] for code in keys[offset : offset + query.size]]
        else:
            rows = self.repo.page_rows(query, order)
        records = (
            self._op_type_page(rows)
            if self.kind == "op_type"
            else self._table_page_records(rows, existing_facts=self.table_facts_for(query))
        )
        if self.kind == "op_type":
            codes = keys if keys is not None else self.repo.toolbar_keys(query)
            metrics, total = self.metrics.op_type_metrics(codes), len(codes)
        else:
            counts = self.repo.status_counts(query, keys)
            metrics, total = self.metrics.status_metrics(counts), counts["total"]
        page = {
            "number": query.number,
            "size": query.size,
            "total": total,
            "pages": page_count(total, query.size),
            "sort": [{"field": query.sort, "direction": query.direction}],
            "metrics": metrics,
        }
        return records, page

    def _op_type_page(self, rows) -> List[ResourceReadRecord]:
        if not rows:
            return []
        self.metrics.op_type_records()
        codes = [row["business_code"] for row in rows]
        dependencies = WorkbenchResourceTableRepository(self.conn, self.logger).assigned_counts("op_type", codes)
        result = []
        for row in rows:
            code = row["business_code"]
            identity = WorkbenchEntityIdentity(row["ref"], "op_type", code, row["revision"], True)
            record = self.metrics.records["op_type"][code]
            state = {
                "identity": asdict(identity),
                "record": record,
                "profile": self.metrics.policies.get(code),
                "dependencies": dependencies[code],
            }
            entity = project_resource(
                "op_type",
                identity,
                state,
                availability=self.metrics.availability(code),
            )
            result.append(ResourceReadRecord(identity, entity, state))
        return result

    def table_facts_for(self, query) -> Optional[ResourceTableFacts]:
        return self.table_facts_by_scope.get(tuple(toolbar_scope(query).items()))

    def table_index(self, query):
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        key = tuple(toolbar_scope(query).items())
        if key not in self.table_indexes:
            if self.kind == "op_type":
                identity_rows = self.repo.toolbar_identities(query)
                facts = ResourceTableFacts(self.metrics, ())
            else:
                records, identity_rows = self.repo.toolbar_records(query)
                facts = capture_index_facts(self.conn, self.logger, self.kind, records, identity_rows)
                self.table_facts_by_scope[key] = facts
            self.table_indexes[key] = facts.index(query, identity_rows)
        return self.table_indexes[key]

    def filter_keys(self, query) -> List[str]:
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        if query.column_filters:
            return self.table_index(query).filter_keys(query)
        return self.repo.toolbar_keys(query)

    def matching_keys(self, query):
        order = sql_order(query)
        if order is None:
            return self.table_index(query).matching_keys(query)
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        return self.repo.toolbar_keys(query, order)

    def matching_identities(self, query) -> List[WorkbenchEntityIdentity]:
        order = sql_order(query)
        if order is None:
            index = self.table_index(query)
            return [
                WorkbenchEntityIdentity(
                    index.rows[code]["ref"], self.kind, code, index.rows[code]["revision"], True
                )
                for code in index.matching_keys(query)
            ]
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        return [
            WorkbenchEntityIdentity(row["ref"], self.kind, row["business_code"], row["revision"], True)
            for row in self.repo.toolbar_identities(query, order)
        ]

    def count_matching(self, query) -> int:
        if query.kind != self.kind:
            raise WorkbenchCommandRejected("invalid_input", "查询类型与当前资源不一致。", 400)
        if query.column_filters:
            return len(self.table_index(query).filter_keys(query))
        return self.repo.toolbar_count(query)

    def facets(self, query, column, search, number, size):
        return self.table_index(query).facets(column, search, number, size)

    def facet_selection(self, query, column, search):
        return self.table_index(query).facet_selection(column, search)

    def _table_page_records(
        self, rows, *, existing_facts: Optional[ResourceTableFacts] = None
    ) -> List[ResourceReadRecord]:
        if not rows:
            return []
        codes = [row["business_code"] for row in rows]
        facts = capture_page_facts(self.conn, self.logger, self.kind, rows, existing_facts)
        states = resource_table_states(facts, self.kind, codes, revisions=self.state_fingerprint())
        result = []
        for code in codes:
            identity = facts.identity(self.kind, code)
            state = states[code]
            result.append(ResourceReadRecord(identity, project_resource(self.kind, identity, state), state))
        return result
