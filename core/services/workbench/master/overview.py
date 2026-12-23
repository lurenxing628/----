"""Eight-domain graph, table queries, exact lookup and complete CSV projection."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_master_overview import DOMAINS, STATUS, MasterOverviewScope
from core.services.workbench.facts.export_cells import csv_cell
from core.shared.pagination import page_count
from core.shared.refs import is_ref

from .overview_calendar import add_calendar
from .overview_facts import Bound, MasterOverviewFacts
from .overview_graph import MasterOverviewGraph, text
from .overview_process import add_process
from .overview_relations import batch_relations, resource_profile_fields
from .overview_resources import add_resources, resource_links

LABELS = dict(DOMAINS)
BASIS = "基础资料与关联检查"
# 清单里的计数列：导出写数，其余列写页面同一格的文字。
_COUNT_COLUMNS = ("filled_fields", "checked_fields", "relation_count", "issue_count")


def cell(row, column):
    value = row[column]
    if column == "domain":
        return LABELS[value]
    if column == "status":
        return STATUS[value]
    return text(value)


def brief(entity):
    return {key: value for key, value in entity.items() if key not in ("fields", "relations", "issues")}


def _matches_row(scope, row, needle):
    if scope.domain != "all" and row["domain"] != scope.domain:
        return False
    if scope.status != "all" and not (
        row["issue_count"] > 0 if scope.status == "attention" else row["status"] == scope.status
    ):
        return False
    if any(value.casefold() not in cell(row, key).casefold() for key, value in scope.column_filters.items()):
        return False
    if not needle:
        return True
    searchable = [row.get(key) for key in ("business_code", "label", "title", "evidence", "summary", "rule")]
    searchable.extend(field["value"] for field in row.get("fields", []))
    return any(needle in text(value).casefold() for value in searchable if value is not None)


@dataclass
class MasterOverviewReadScope:
    facts: Any
    graph: MasterOverviewGraph
    entities: List[Dict[str, Any]]
    entity_by_key: Dict[Tuple[str, str], Dict[str, Any]]
    issues: List[Dict[str, Any]]

    @classmethod
    def from_graph(cls, facts: Any, graph: MasterOverviewGraph) -> MasterOverviewReadScope:
        entities = graph.finalize()
        entity_by_key = {(row["domain"], row["ref"]): row for row in entities}
        issues = [
            {**issue, "issue_count": entity["issue_count"], "relation_count": entity["relation_count"]}
            for entity in entities
            for issue in entity["issues"]
        ]
        return cls(facts=facts, graph=graph, entities=entities, entity_by_key=entity_by_key, issues=issues)

    def overview(self):
        by_domain = {domain: [] for domain, _ in DOMAINS}
        for entity in self.entities:
            by_domain[entity["domain"]].append(entity)
        domains = [
            {
                "id": domain,
                "label": label,
                "count": len(by_domain[domain]),
                "attention": sum(bool(row["issue_count"]) for row in by_domain[domain]),
                "unknown": sum(not row["checks_complete"] for row in by_domain[domain]),
            }
            for domain, label in DOMAINS
        ]
        return {
            "domains": domains,
            "basis": BASIS,
            "stats": {
                "entities": len(self.entities),
                "issues": len(self.issues),
                "affected": sum(bool(row["issue_count"]) for row in self.entities),
                "relations": len(self.graph.edges),
            },
        }

    def matched(self, scope):
        rows = self.issues if scope.view == "issues" else self.entities
        needle = scope.query.casefold()
        matched = [row for row in rows if _matches_row(scope, row, needle)]
        matched.sort(key=lambda row: (row["business_code"], row["key"]))
        matched.sort(key=lambda row: row[scope.sort], reverse=scope.direction == "desc")
        return matched

    def page(self, scope, number, *, matched_rows=None, selected_entity=None):
        rows = self.matched(scope) if matched_rows is None else matched_rows
        pages = page_count(len(rows), scope.size)
        if number > pages:
            raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
        start = (number - 1) * scope.size
        page_rows = rows[start : start + scope.size]
        default_op_type_category = (
            "external"
            if scope.domain == "opType"
            and rows
            and all(row["target"]["context"]["category"] == "external" for row in rows)
            else "internal"
        )
        return {
            "rows": [brief(row) for row in page_rows],
            "scope": scope.values(),
            "overview": self.overview(),
            "default_op_type_category": default_op_type_category,
            "selected_detail": self._detail(scope, selected_entity, "issues", 1)
            if selected_entity is not None
            else None,
            "page": {"number": number, "size": scope.size, "total": len(rows), "pages": pages},
        }

    def resolve(self, domain, ref):
        if domain not in LABELS or not is_ref(ref):
            raise WorkbenchCommandRejected("entity_not_found", "这条记录已失效，请重新选择。", 404)
        entity = self.entity_by_key.get((domain, ref))
        if entity is None:
            raise WorkbenchCommandRejected(
                "entity_not_found", "这条资料已经不在了，或者来源还没读取。请刷新后重新选择。", 404
            )
        return entity

    def detail(self, scope, domain, ref, section, page):
        entity = self.resolve(domain, ref)
        needle = scope.query.casefold()
        candidates = (
            (
                {**issue, "issue_count": entity["issue_count"], "relation_count": entity["relation_count"]}
                for issue in entity["issues"]
            )
            if scope.view == "issues"
            else (entity,)
        )
        if not any(_matches_row(scope, row, needle) for row in candidates):
            raise WorkbenchCommandRejected(
                "scope_mismatch", "这条资料不在当前筛选范围里。请先清除筛选，或者从相关项里点进去。", 409
            )
        return self._detail(scope, entity, section, page)

    def _detail(self, scope, entity, section, page):
        rows = entity[section]
        pages = page_count(len(rows), 10)
        number = min(page, pages)
        return {
            "entity": brief(entity),
            "scope": scope.values(),
            "section": section,
            "rows": rows[(number - 1) * 10 : number * 10],
            "counts": {name: len(entity[name]) for name in ("issues", "relations", "fields")},
            "page": {"number": number, "size": 10, "total": len(rows), "pages": pages},
        }

    def locate(self, old_scope, domain, ref):
        entity = self.resolve(domain, ref)
        scope = MasterOverviewScope(
            view="entities", domain=domain, sort="business_code", direction="asc", size=old_scope.size
        )
        rows = self.matched(scope)
        number = next(index for index, row in enumerate(rows) if row["ref"] == ref) // scope.size + 1
        result = self.page(scope, number, matched_rows=rows, selected_entity=entity)
        result["selected"] = {"domain": domain, "entity_ref": entity["ref"]}
        return scope, result

    def csv(self, scope):
        rows = self.matched(scope)
        columns = (("domain", "资料类别"), ("business_code", "编号"), ("label", "名称"))
        columns += (
            (("title", "待维护项"), ("evidence", "当前记录"), ("action", "维护建议"), ("rule", "检查规则编号"))
            if scope.view == "issues"
            else (
                ("status", "检查状态"),
                ("filled_fields", "已填项"),
                ("checked_fields", "检查项"),
                ("relation_count", "关联项"),
                ("issue_count", "待维护项"),
                ("summary", "检查结果"),
            )
        )
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\r\n", quoting=csv.QUOTE_ALL)
        writer.writerow([label for _, label in columns])
        for row in rows:
            writer.writerow([csv_cell(row[key] if key in _COUNT_COLUMNS else cell(row, key)) for key, _ in columns])
        return ("\ufeff" + output.getvalue()).encode("utf-8"), len(rows)


class MasterOverviewService:
    def __init__(self, conn):
        self.facts = MasterOverviewFacts(conn)

    def read(
        self, *, as_of: datetime, bind_snapshot: Callable[[Dict[str, Any], str], Bound]
    ) -> Tuple[MasterOverviewReadScope, Bound]:
        """读事务只读来源修订、绑定读取范围并整批拉取资料表；身份索引、外协诊断、关联图和各视图都在事务外构建，不占着读锁。

        ``bind_snapshot(state, as_of)`` 由路由给出，在读事务里拉表之前绑定这次读取；它的返回值（路由的读快照）随视图一起交回。"""
        fact_scope, bound = self.facts.read(as_of=as_of, bind_snapshot=bind_snapshot)
        graph = MasterOverviewGraph(fact_scope)
        add_resources(graph)
        add_process(graph)
        add_calendar(graph)
        resource_links(graph)
        resource_profile_fields(graph)
        batch_relations(graph)
        return MasterOverviewReadScope.from_graph(fact_scope, graph), bound
