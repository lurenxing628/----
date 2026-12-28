"""Explicit per-snapshot fact scope for process reads, exports, route previews and file imports.

A scope reads either the whole template catalog or the closure of some parts: a detail reader's part, or the
parts a collection file names. A closure is those parts with all their operations and external groups: the composite
foreign key on ``PartOperations(part_no, ext_group_id)`` keeps every group an operation names among its own part's.
Its fingerprint, a fixed-length digest, carries that closure itself, so writes outside it never make the scope stale.
Only a detail reader resolves a part identity, once, when its snapshot opens. A whole-catalog scope can still read the
closure of just the parts a list export selects.

Template rows carry only the template tables and their own identities; how many batches use a part is read apart,
for display alone, so no fingerprint of these rows binds it. A read that judges or displays the op types and suppliers
they name joins those dictionary rows in memory: a route read (``route_facts()``) from the op types, and from the
outsourcing catalogs only when a route or a choice it shows needs them; a list from the outsourcing catalogs only when
an operation waits for a supplier; a detail from both, which also show which suppliers can take each op type. The scope
reads each catalog tier, the op types or the outsourcing catalogs, at most once, and which suppliers can take each op
type (``availability``) once from them. A dictionary rename thus never changes a template row, and a read that read no
dictionary binds none of them. A command that plans routes after its read snapshot closes reads them inside it once
(``ProcessFactScope.route_reads``), into rows that plan and fingerprint with no connection (``ProcessRouteReads``)."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple, Union

from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.process.template_source import SupplierAvailability
from core.services.process.workflow_state import project_part_workflow
from core.services.workbench.facts.source_revisions import PROCESS_SHARED_DICTIONARY_KEYS, PROCESS_SOURCE_KEYS
from core.shared.pagination import page_count
from core.shared.refs import is_ref

from .projection import (
    operation_counts,
    project_group,
    project_operation,
    project_part_counts,
    supplier_columns,
)
from .route_facts import ProcessRouteFacts
from .table import ProcessTable, business_code_facet_index, filter_part_identities
from .template_facts import ProcessRawFacts, ProcessWorkflowFacts, ReferenceCatalog, workflow_facts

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


def _active_refs(catalog: ReferenceCatalog) -> Dict[str, str]:
    """The active ref of each entity ``catalog``'s identities name, by entity key."""
    return {row["entity_key"]: row["ref"] for row in catalog.identities}


def _judged_rows(
    raw: ProcessRawFacts, op_types: ReferenceCatalog, outsourcing: ReferenceCatalog
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str], Dict[str, str]]:
    """``raw``'s operations and groups with the op type and supplier each names joined in from the ``op_types`` and
    ``outsourcing`` catalogs, under the column names the projections read, together with the active ref maps for both
    catalogs; a row naming none joins ``None``. The operation and group columns' foreign keys keep every row they name
    in the same snapshot, and each such row carries its active ref."""
    types = {row["op_type_id"]: row for row in op_types.references["OpTypes"]}
    suppliers = {row["supplier_id"]: row for row in outsourcing.references["Suppliers"]}
    op_type_refs, supplier_refs = _active_refs(op_types), _active_refs(outsourcing)

    def op_type_columns(row):
        op_type_id = row["op_type_id"]
        if op_type_id is None:
            return {"op_type_label": None, "op_type_category": None, "op_type_ref": None}
        op_type = types[op_type_id]
        return {
            "op_type_label": op_type["name"],
            "op_type_category": op_type["category"],
            "op_type_ref": op_type_refs[op_type_id],
        }

    operations = [
        {**row, **op_type_columns(row), **_supplier_columns_of(row, suppliers, supplier_refs)} for row in raw.operations
    ]
    groups = join_group_suppliers(raw.groups, suppliers, supplier_refs)
    return operations, groups, op_type_refs, supplier_refs


def _bound_state(
    revisions: Dict[str, int], bound: Tuple[str, ...], shared_dictionaries: Union[bool, Dict[str, Any]]
) -> Dict[str, Any]:
    """The JSON value a fingerprint reads before any closure text: the ``bound`` revisions, plus the shared dictionary
    rows and identities themselves when ``shared_dictionaries`` is a ``dict``."""
    state: Dict[str, Any] = {"revisions": {key: revisions[key] for key in bound}}
    if isinstance(shared_dictionaries, dict):
        state["shared_references"] = shared_dictionaries
    return state


def _closure_text(targets: Tuple[str, ...], raw: ProcessRawFacts) -> bytes:
    """The closure's rows as a fingerprint binds them: a requested code with no part as ``None``, so creating that part
    makes the fingerprint stale."""
    parts: Dict[str, Any] = dict.fromkeys(targets)
    parts.update((row["part_no"], row) for row in raw.parts)
    return content_text({"parts": parts, "operations": raw.operations, "groups": raw.groups}).encode("utf-8")


def _digest(state: Dict[str, Any], closure_text: Optional[bytes]) -> str:
    """The 32-hex-digit blake2b digest of ``state`` read as one JSON value and then a closure's text, so the two never
    run into each other."""
    digest = hashlib.blake2b(content_text(state).encode("utf-8"), digest_size=16)
    if closure_text is not None:
        digest.update(closure_text)
    return digest.hexdigest()


@dataclass(frozen=True)
class ProcessRouteReads:
    """The closure of some parts with both shared-dictionary tiers, read inside one snapshot
    (``ProcessFactScope.route_reads``): route plans over it and its fingerprint need no connection afterwards."""

    targets: Tuple[str, ...]
    raw: ProcessRawFacts
    op_types: ReferenceCatalog
    outsourcing: ReferenceCatalog

    def route_facts(self) -> ProcessRouteFacts:
        return ProcessRouteFacts(
            self.raw, self.op_types, lambda: self.outsourcing, SupplierAvailability(lambda: self.outsourcing.references)
        )

    def state_fingerprint(self, *, shared_references: Union[Literal[False], Dict[str, Any]]) -> str:
        """``ProcessFactScope.state_fingerprint(shared_dictionaries=shared_references)`` of a scope reading this
        closure: the shared dictionary rows and identities its plans read (``False``: none) and the closure's rows."""
        return _digest(_bound_state({}, (), shared_references), _closure_text(self.targets, self.raw))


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
    route_cache: Optional[ProcessRouteFacts] = None
    table_cache: Dict[Tuple[str, Optional[str]], ProcessTable] = field(default_factory=dict)

    @property
    def repo(self):
        return self.reader.repo

    @property
    def part_ref(self) -> Optional[str]:
        return self.reader.part_ref

    def state_fingerprint(
        self,
        *,
        shared_dictionaries: Union[bool, Dict[str, Any]] = True,
        revision_keys: Tuple[str, ...] = PROCESS_SOURCE_KEYS,
    ) -> str:
        """The 32-hex-digit blake2b digest of the facts this scope's reads depend on.

        The whole catalog binds the declared ``revision_keys`` (``PROCESS_SOURCE_KEYS`` by default, or the narrower
        positive template/dictionary revision set for empty-refs bulk op-type matching). A closure binds its own rows
        instead, serialized once for every fingerprint of this scope (``closure_text``), plus ``shared_dictionaries``:
        ``True`` binds the shared dictionaries' table revisions, ``False`` binds none, and a ``dict`` binds only the
        referenced dictionary rows and identities. The digest reads the bound revisions and shared references as one
        JSON value and then the closure's text, so the two never run into each other."""
        if self.targets is None:
            return _digest(_bound_state(self.revisions, revision_keys, shared_dictionaries), None)
        if self.closure_text is None:
            self.closure_text = _closure_text(self.targets, self.raw_facts())
        bound = PROCESS_SHARED_DICTIONARY_KEYS if shared_dictionaries is True else ()
        return _digest(_bound_state(self.revisions, bound, shared_dictionaries), self.closure_text)

    def raw_facts(self) -> ProcessRawFacts:
        """The template rows this scope reads, once: the closure of ``targets`` with bounded queries, or the whole
        catalog."""
        if self.raw is None:
            if self.targets is None:
                self.raw = ProcessRawFacts(self.repo.parts(), self.repo.operations(), self.repo.groups())
            else:
                self.raw = self.closure_facts(self.targets)
        return self.raw

    def hours_op_type_names(self, facts: ProcessRawFacts) -> Dict[str, str]:
        """Batch-read current effective op-type names for active bound operations in ``facts``."""
        op_type_ids = {
            row["op_type_id"] for row in facts.operations if row["status"] == "active" and row["op_type_id"] is not None
        }
        return self.repo.op_type_names_by_ids(op_type_ids)

    def closure_facts(self, codes) -> ProcessRawFacts:
        """The template rows of the closure of the part ``codes``, read now under this snapshot with bounded queries:
        a whole-catalog scope reads just the parts a selection names this way."""
        return ProcessRawFacts(*self.repo.part_closure(codes))

    def route_reads(self, codes: Tuple[str, ...]) -> ProcessRouteReads:
        """The closure of the part ``codes`` and both shared-dictionary tiers, read now under this snapshot, for route
        plans made after it closes."""
        return ProcessRouteReads(codes, self.closure_facts(codes), self.op_type_catalog(), self.outsourcing_catalog())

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

    @cached_property
    def availability(self) -> SupplierAvailability:
        """Which suppliers can take each op type, from the outsourcing catalogs, read the first time an operation
        waits for a supplier, a route suggests one or a detail shows them."""
        return SupplierAvailability(lambda: self.outsourcing_catalog().references)

    def route_facts(self) -> ProcessRouteFacts:
        """The route facts of this scope's template rows, built once: they read the op types now and the outsourcing
        catalogs the first time a plan needs them."""
        if self.route_cache is None:
            self.route_cache = ProcessRouteFacts(
                self.raw_facts(), self.op_type_catalog(), self.outsourcing_catalog, self.availability
            )
        return self.route_cache

    def _part_entities(self, rows) -> List[Dict[str, Any]]:
        """The list entities of part ``rows``: the counts of each part's active operations, read for all of them in one
        query, and how many batches use it, read apart for display."""
        codes = [row["part_no"] for row in rows]
        batches = self.repo.batch_counts(codes)
        active = defaultdict(list)
        for op in self.repo.active_operation_choices(codes):
            active[op["part_no"]].append(op)
        entities = []
        for row in rows:
            operations = active[row["part_no"]]
            counts = operation_counts(operations, [self.availability.pending(op) for op in operations])
            entities.append(
                project_part_counts(
                    row, batch_count=batches.get(row["part_no"], 0), counts=counts, workflow=project_part_workflow(row)
                )
            )
        return entities

    def matching_part_codes(self, query) -> List[str]:
        """Active ``part_no`` matching ``query`` without loading batches, operation choices or outsourcing catalogs."""
        if not query.column_filters:
            return self.repo.part_codes(query)
        need_op_count = "operation_count" in query.column_filters
        rows = self.repo.part_identity_rows(query, include_op_count=need_op_count)
        return [
            row["part_no"] for row in filter_part_identities(rows, query, include_op_count=need_op_count, ordered=False)
        ]

    def matching_part_identities(self, query) -> List[Dict[str, Any]]:
        """Ordered active ``(part_no, ref)`` rows matching ``query`` for filtered exports without full table projection."""
        if not query.column_filters:
            return self.repo.ordered_part_identities(query)
        need_op_count = "operation_count" in query.column_filters or any(
            item["field"] == "operation_count" for item in query.ordering()
        )
        rows = self.repo.part_identity_rows(query, include_op_count=need_op_count)
        return filter_part_identities(rows, query, include_op_count=need_op_count, ordered=True)

    def table(self, query) -> ProcessTable:
        key = (query.query.casefold(), query.stage)
        cached = self.table_cache.get(key)
        if cached is not None:
            return cached
        built = ProcessTable(self._part_entities(self.repo.part_table_summaries(query)))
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
            return {**self.table(query).page(query), "capabilities": {"process.create": True}, "blocked_reasons": []}
        counts, rows = self.repo.page_parts(query)
        total = counts["total"]
        return {
            "entities": self._part_entities(rows),
            "page": {
                "number": query.number,
                "size": query.size,
                "total": total,
                "pages": page_count(total, query.size),
                "sort": query.ordering(),
            },
            "metrics": {"scope": "filtered", "counts": counts},
            "capabilities": {"process.create": True},
            "blocked_reasons": [],
        }

    def resolved_detail(self):
        """The detail part's projection from its single-part closure, judged against the op-type and outsourcing
        catalogs, with which suppliers can take each op type (``supplier_candidates``), every op type a source draft
        may choose."""
        rows = self.raw_facts()
        op_types, outsourcing = self.op_type_catalog(), self.outsourcing_catalog()
        operations, groups, op_type_refs, supplier_refs = _judged_rows(rows, op_types, outsourcing)
        workflow = workflow_facts(ProcessRawFacts(rows.parts, operations, groups), outsourcing.references)
        entity = self._project_detail(self.part_row(), operations, groups, workflow)
        entity["supplier_candidates"] = {
            op_type_refs[op_type_id]: [supplier_refs[supplier_id] for supplier_id in suppliers]
            for op_type_id, suppliers in self.availability.candidates.items()
        }
        return entity

    def _project_detail(self, row, operations, part_groups, workflow: ProcessWorkflowFacts):
        part_no = row["part_no"]
        part = workflow.parts[part_no]
        active = [op for op in operations if op["status"] == "active"]
        # 每道活跃工序的待选原因只判一次，逐道显示与零件计数共用。
        pending = {op["id"]: self.availability.pending(op) for op in active}
        entity = project_part_counts(
            row,
            batch_count=self.repo.batch_counts([part_no]).get(part_no, 0),
            counts=operation_counts(active, pending.values()),
            workflow=part.workflow,
        )
        # 段头与工序共用 workflow.source_facts 对目标零件本件闭包算好的单次成员索引与 group_issues。
        group_issues = workflow.source_facts.group_issues
        groups = {group["group_id"]: project_group(group, group_issues[group["group_id"]]) for group in part_groups}
        entity.update(
            {
                "operations": [
                    project_operation(
                        item,
                        part.confirmations[item["id"]],
                        workflow.source_facts,
                        None if item["ext_group_id"] is None else groups[item["ext_group_id"]],
                        pending[item["id"]] if item["status"] == "active" else None,
                    )
                    for item in operations
                ],
                "external_groups": list(groups.values()),
            }
        )
        return entity
