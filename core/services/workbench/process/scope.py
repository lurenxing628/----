"""Explicit per-snapshot fact scope for process reads, exports, route previews and file imports.

A scope reads either the whole template catalog or the closure of some parts: a detail reader's part, or the
parts a collection file names. A closure is those parts with all their operations and external groups: the composite
foreign key on ``PartOperations(part_no, ext_group_id)`` keeps every group an operation names among its own part's.
Its fingerprint, a fixed-length digest, carries that closure itself, so writes outside it never make the scope stale.
Only a detail reader resolves a part identity, once, when its snapshot opens. A whole-catalog scope can still read the
closure of just the parts a list export selects.

Template rows carry only the template tables and their own identities. A read that judges or displays the op types
and suppliers they name joins those dictionary rows in memory: a route read (``route_facts()``) from the op types, and
from the outsourcing catalogs only when a route or a choice it shows needs them; a detail from only the ones its
closure names. The scope reads each catalog tier, the op types or the outsourcing catalogs, at most once. A dictionary
rename thus never changes a template row, and a read that read no dictionary binds none of them."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.process.workflow_state import project_part_workflow
from core.services.workbench.facts.source_revisions import PROCESS_SHARED_DICTIONARY_KEYS, PROCESS_SOURCE_KEYS
from core.shared.pagination import page_count
from core.shared.refs import is_ref

from .projection import (
    project_group,
    project_operation,
    project_part,
    project_part_counts,
    supplier_columns,
)
from .route_facts import ProcessRouteFacts
from .table import ProcessTable, business_code_facet_index
from .template_facts import (
    PartWorkflows,
    ProcessRawFacts,
    ProcessWorkflowFacts,
    ReferenceCatalog,
    part_workflows,
    workflow_facts,
)

if TYPE_CHECKING:
    from .queries import WorkbenchProcessQueryService


def check_part_ref(ref):
    """A part ref is 48 lowercase hex characters; anything else names no part."""
    if not is_ref(ref):
        raise WorkbenchCommandRejected("entity_not_found", "零件记录不存在，请返回列表重新选择。", 404)


def _supplier_columns_of(row, suppliers, supplier_refs) -> Dict[str, Any]:
    supplier_id = row["supplier_id"]
    if supplier_id is None:
        return supplier_columns(None, None)
    return supplier_columns(suppliers[supplier_id], supplier_refs[supplier_id])


def join_group_suppliers(groups, suppliers, supplier_refs) -> List[Dict[str, Any]]:
    """Each row of ``groups`` with the supplier columns ``project_group`` reads joined in from ``suppliers`` (by
    ``supplier_id``) and ``supplier_refs`` (active ``ref`` by ``supplier_id``); a row naming none joins ``None``."""
    return [{**row, **_supplier_columns_of(row, suppliers, supplier_refs)} for row in groups]


def _judged_rows(raw: ProcessRawFacts, references, identities) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``raw``'s operations and groups with the op type and supplier each names joined in from ``references`` and
    their active ``identities``, under the column names the projections read; a row naming none joins ``None``.
    ``references`` hold every row ``raw`` names: the operation and group columns' foreign keys keep those rows in the
    same snapshot, and each such row carries its active ref."""
    types = {row["op_type_id"]: row for row in references["OpTypes"]}
    suppliers = {row["supplier_id"]: row for row in references["Suppliers"]}
    op_type_refs = {row["entity_key"]: row["ref"] for row in identities if row["kind"] == "op_type"}
    supplier_refs = {row["entity_key"]: row["ref"] for row in identities if row["kind"] == "supplier"}

    def op_type_columns(row):
        op_type_id = row["op_type_id"]
        if op_type_id is None:
            return {"op_type_label": None, "op_type_category": None, "op_type_ref": None}
        op_type = types[op_type_id]
        return {"op_type_label": op_type["name"], "op_type_category": op_type["category"],
                "op_type_ref": op_type_refs[op_type_id]}

    operations = [{**row, **op_type_columns(row), **_supplier_columns_of(row, suppliers, supplier_refs)}
                  for row in raw.operations]
    groups = join_group_suppliers(raw.groups, suppliers, supplier_refs)
    return operations, groups


@dataclass
class ProcessFactScope:
    reader: WorkbenchProcessQueryService
    # The process source revisions, read first when the snapshot opened: they pin its SQLite read snapshot.
    revisions: Dict[str, int]
    # The part codes whose closure this scope reads; None reads the whole template catalog.
    targets: Optional[Tuple[str, ...]]
    # The detail reader's part, resolved once when the snapshot opened; None when its ref names no active part.
    part: Optional[WorkbenchEntityIdentity]
    raw: Optional[ProcessRawFacts] = None
    # The closure's rows serialized once, for every fingerprint of this closure (``state_fingerprint``).
    closure_text: Optional[bytes] = None
    # The two shared-dictionary tiers, each read at most once: the op types, and the outsourcing catalogs.
    op_type_rows: Optional[ReferenceCatalog] = None
    outsourcing_rows: Optional[ReferenceCatalog] = None
    workflow_cache: Optional[PartWorkflows] = None
    route_cache: Optional[ProcessRouteFacts] = None
    table_cache: Dict[Tuple[str, Optional[str]], ProcessTable] = field(default_factory=dict)

    @property
    def repo(self):
        return self.reader.repo

    @property
    def part_ref(self) -> Optional[str]:
        return self.reader.part_ref

    def state_fingerprint(self, *, shared_dictionaries: Union[bool, Dict[str, Any]] = True) -> str:
        """The 32-hex-digit blake2b digest of the facts this scope's reads depend on.

        The whole catalog binds its source revisions. A closure binds its own rows instead, serialized once for
        every fingerprint of this scope (``closure_text``), plus ``shared_dictionaries``: ``True`` binds the shared
        dictionaries' table revisions, ``False`` binds none, and a ``dict`` binds only the referenced dictionary rows
        and identities. The digest reads the bound revisions and shared references as one JSON value and then the
        closure's text, so the two never run into each other."""
        bound = (
            PROCESS_SOURCE_KEYS
            if self.targets is None
            else (PROCESS_SHARED_DICTIONARY_KEYS if shared_dictionaries is True else ())
        )
        state: Dict[str, Any] = {"revisions": {key: self.revisions[key] for key in bound}}
        if isinstance(shared_dictionaries, dict):
            state["shared_references"] = shared_dictionaries
        digest = hashlib.blake2b(content_text(state).encode("utf-8"), digest_size=16)
        if self.targets is not None:
            digest.update(self._closure_text(self.targets))
        return digest.hexdigest()

    def _closure_text(self, targets: Tuple[str, ...]) -> bytes:
        """The closure's rows as a fingerprint binds them, serialized the first time one does: a requested code with
        no part as ``None``, so creating that part makes the fingerprint stale."""
        if self.closure_text is None:
            raw = self.raw_facts()
            parts: Dict[str, Any] = dict.fromkeys(targets)
            parts.update((row["part_no"], row) for row in raw.parts)
            closure = {"parts": parts, "operations": raw.operations, "groups": raw.groups}
            self.closure_text = content_text(closure).encode("utf-8")
        return self.closure_text

    def raw_facts(self) -> ProcessRawFacts:
        """The template rows this scope reads, once: the closure of ``targets`` with bounded queries, or the whole
        catalog."""
        if self.raw is None:
            if self.targets is None:
                self.raw = ProcessRawFacts(self.repo.parts(), self.repo.operations(), self.repo.groups())
            else:
                self.raw = self.closure_facts(self.targets)
        return self.raw

    def closure_facts(self, codes) -> ProcessRawFacts:
        """The template rows of the closure of the part ``codes``, read now under this snapshot with bounded queries:
        a whole-catalog scope reads just the parts a selection names this way."""
        return ProcessRawFacts(*self.repo.part_closure(codes))

    def op_type_catalog(self) -> ReferenceCatalog:
        """The OpTypes rows and the identities naming op types, read once."""
        if self.op_type_rows is None:
            self.op_type_rows = ReferenceCatalog(*self.repo.op_type_catalog())
        return self.op_type_rows

    def outsourcing_catalog(self) -> ReferenceCatalog:
        """The supplier, supplier capability and profile, and op-type policy rows, and the identities naming suppliers,
        read once."""
        if self.outsourcing_rows is None:
            self.outsourcing_rows = ReferenceCatalog(*self.repo.outsourcing_catalog())
        return self.outsourcing_rows

    def workflows(self) -> PartWorkflows:
        """The workflows and operation confirmations of this scope's template rows, from their persisted stamps alone."""
        if self.workflow_cache is None:
            self.workflow_cache = part_workflows(self.raw_facts())
        return self.workflow_cache

    def route_facts(self) -> ProcessRouteFacts:
        """The route facts of this scope's template rows, built once: they read the op types now and the outsourcing
        catalogs the first time a plan needs them."""
        if self.route_cache is None:
            self.route_cache = ProcessRouteFacts(self.raw_facts(), self.op_type_catalog(), self.outsourcing_catalog)
        return self.route_cache

    def table(self, query) -> ProcessTable:
        key = (query.query.casefold(), query.stage)
        cached = self.table_cache.get(key)
        if cached is not None:
            return cached
        summaries = self.repo.part_table_summaries(query)
        built = ProcessTable([
            project_part_counts(
                row,
                active_count=row["active_count"],
                internal_count=row["internal_count"],
                external_count=row["external_count"],
                workflow=project_part_workflow(row),
            )
            for row in summaries
        ])
        self.table_cache[key] = built
        return built

    def _facet_source(self, query, column):
        key = (query.query.casefold(), query.stage)
        cached = self.table_cache.get(key)
        if cached is not None or column != "business_code" or any(other != column for other in query.column_filters):
            table = cached if cached is not None else self.table(query)
            return table.facet_index(query, column)
        return business_code_facet_index(self.repo.part_codes(query))

    def facets(self, query, column, search, number, size):
        return self._facet_source(query, column).facets(column, search, number, size)

    def facet_selection(self, query, column, search):
        return self._facet_source(query, column).facet_selection(column, search)

    def resolve(self, ref):
        check_part_ref(ref)
        return self.identity_of(ref)

    def identity_of(self, ref):
        """The identity of the detail part ``ref``, resolved once when the snapshot opened."""
        if self.part is None or self.part.ref != ref:
            raise WorkbenchCommandRejected("entity_not_found", "这个零件已经不在了。请刷新列表后重新选择。", 404)
        return self.part

    def part_row(self) -> Dict[str, Any]:
        """The single-part closure's Parts row, kept in this snapshot by its active identity."""
        return self.raw_facts().parts[0]

    def page(self, query):
        if query.column_filters:
            return {**self.table(query).page(query), "create_context": None}
        counts, rows = self.repo.page_parts(query)
        total = counts["total"]
        entities = [
            project_part_counts(
                row,
                active_count=row["active_count"],
                internal_count=row["internal_count"],
                external_count=row["external_count"],
                workflow=project_part_workflow(row),
            )
            for row in rows
        ]
        return {
            "entities": entities,
            "page": {
                "number": query.number,
                "size": query.size,
                "total": total,
                "pages": page_count(total, query.size),
                "sort": query.ordering(),
            },
            "metrics": {"scope": "filtered", "counts": counts},
            "create_context": None,
        }

    def resolved_detail(self):
        """The detail part's projection from its single-part closure, judged against only the op types and suppliers
        that closure's operations and groups name."""
        rows = self.raw_facts()
        op_type_ids = {row["op_type_id"] for row in rows.operations if row["op_type_id"] is not None}
        supplier_ids = {row["supplier_id"] for row in rows.operations + rows.groups if row["supplier_id"] is not None}
        references, identities = self.repo.references_by_ids(op_type_ids, supplier_ids)
        operations, groups = _judged_rows(rows, references, identities)
        judged = ProcessRawFacts(rows.parts, operations, groups)
        row = self.part_row()
        return self._project_detail(row, operations, groups, workflow_facts(judged, references))

    def _project_detail(self, row, operations, part_groups, workflow: ProcessWorkflowFacts):
        part = workflow.parts[row["part_no"]]
        entity = project_part(row, operations, part.workflow)
        # 段头与工序共用 workflow.source_facts 对目标零件本件闭包算好的单次成员索引与 group_issues。
        group_issues = workflow.source_facts.group_issues
        groups = {
            group["group_id"]: project_group(group, group_issues[group["group_id"]])
            for group in part_groups
        }
        entity.update({
            "operations": [
                project_operation(
                    item,
                    part.confirmations[item["id"]],
                    workflow.source_facts,
                    None if item["ext_group_id"] is None else groups[item["ext_group_id"]],
                )
                for item in operations
            ],
            "external_groups": list(groups.values()),
        })
        return entity
