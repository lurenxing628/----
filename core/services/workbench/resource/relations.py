"""Op-type relation inspection, never a scheduling candidate or write-context API."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass

from core.infrastructure.transaction import TransactionManager
from core.models.resource_capabilities import supports_source
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.personnel.operator_qualification import OperatorQualificationService
from core.services.workbench.facts.source_revisions import (
    RESOURCE_RELATION_SOURCE_KEYS_BY_RELATION,
    read_source_revisions,
)
from core.shared.pagination import page_count
from core.shared.refs import is_ref
from data.repositories.workbench_resource_relation_repo import WorkbenchResourceRelationRepository

from .relations_projection import RELATION_BASIS, RELATION_KINDS, relation_entity


@dataclass(frozen=True)
class ResourceRelationRequest:
    relation: str
    query: str = ""
    number: int = 1
    size: int = 20

    def __post_init__(self):
        if type(self.relation) is not str or self.relation not in RELATION_KINDS:
            raise WorkbenchCommandRejected(
                "invalid_input", "关联类型填得不对，列表没有打开。请选择设备、人员或供应商。", 400
            )
        ResourcePageRequest(RELATION_KINDS[self.relation], query=self.query, number=self.number, size=self.size)

    def scope(self, parent_ref):
        return {
            "kind": "op_type_relations",
            "parent_ref": parent_ref,
            "relation": self.relation,
            "query": self.query,
            "size": self.size,
            "sort": "business_code",
            "direction": "asc",
        }


class WorkbenchResourceRelationService:
    def __init__(self, conn, logger=None):
        self.conn, self.logger = conn, logger
        self.repo = WorkbenchResourceRelationRepository(conn, logger=logger)

    def _parent(self, kind, ref, relation):
        if kind != "op_type":
            raise WorkbenchCommandRejected(
                "entity_not_found", "这个工种记录已失效，列表没有打开。请从工种列表重新选择。", 404
            )
        parent = self.repo.parent(ref) if is_ref(ref) else None
        if parent is None:
            raise WorkbenchCommandRejected("entity_not_found", "这个工种已经删除了。请从工种列表重新选择。", 404)
        allowed = (("machines", "operators") if supports_source(parent["category"], "internal") else ()) + (
            ("suppliers",) if supports_source(parent["category"], "external") else ()
        )
        if relation not in allowed:
            raise WorkbenchCommandRejected(
                "invalid_input", "这个工种的归属看不了这一类关联，查询范围没有变。请换一个关联类型。", 400
            )
        identity = WorkbenchEntityIdentity(parent["ref"], "op_type", parent["entity_key"], parent["revision"], True)
        return identity, parent

    @contextmanager
    def read_snapshot(self, kind, ref, query, *, bind_snapshot):
        with TransactionManager(self.conn).transaction():
            identity, parent = self._parent(kind, ref, query.relation)
            revisions = read_source_revisions(self.conn, RESOURCE_RELATION_SOURCE_KEYS_BY_RELATION[query.relation])
            fingerprint = {
                "parent": {"ref": identity.ref, "entity_key": identity.entity_key, "category": parent["category"]},
                "revisions": revisions,
            }
            snapshot = bind_snapshot(fingerprint)
            data = self._page(identity, query)
            yield snapshot, data

    @staticmethod
    def _qualifications(records, skills):
        profiles = [{"operator_id": code, "skills_declared": row["skills_declared"]} for code, row in records.items()]
        return OperatorQualificationService.project_facts(profiles, skills)

    def _page(self, parent, query):
        start = (query.number - 1) * query.size
        page_rows, total = self.repo.page(
            parent.entity_key, query.relation, query.query, offset=start, limit=query.size
        )
        pages = page_count(total, query.size)
        if query.number > pages:
            raise WorkbenchCommandRejected("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
        qualifications = {}
        authorizations = {}
        if query.relation == "operators" and page_rows:
            page_records = {row["business_code"]: row for row in page_rows}
            facts = self.repo.operator_facts(list(page_records), parent.entity_key)
            qualifications = self._qualifications(page_records, facts["skills"])
            authorizations = defaultdict(list)
            for row in facts["authorizations"]:
                authorizations[row["operator_id"]].append(row)
        entities = [
            relation_entity(
                row,
                query.relation,
                parent.entity_key,
                qualifications,
                authorizations[row["business_code"]] if query.relation == "operators" else (),
            )
            for row in page_rows
        ]
        return {
            "parent_ref": parent.ref,
            "parent_kind": "op_type",
            "relation": query.relation,
            "basis": dict(RELATION_BASIS[query.relation]),
            "entities": entities,
            "page": {
                "number": query.number,
                "size": query.size,
                "total": total,
                "pages": pages,
                "sort": [{"field": "business_code", "direction": "asc"}],
            },
        }
