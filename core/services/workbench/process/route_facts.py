"""Indexes one snapshot's route plans share: parsing, retained choices, default segments and file application.

Route facts read the op types when they are built, and the outsourcing catalogs (suppliers, their capabilities and
profiles, the op-type policies) only the first time a plan needs one of their rows (``outsourcing``): an outsourced
operation a plan inserts or rebinds, or a stored operation or external group whose supplier a plan shows. Routes of
internal work alone, over templates that name no supplier, never read them; the scope that owns these facts reads them
at most once. The active suppliers' capability pairs (``capability_pairs``) are collected once, for a supplier
suggestion or a default segment, and the default-segment catalog (``default_catalog``) is built only for a default
segment; showing a supplier alone builds neither."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable, Dict, List, Set, Tuple, Union

from core.models.resource_capabilities import active_capability_pairs
from core.services.process.template_source import external_group_issues

from . import group_defaults
from .projection import project_group, supplier_columns
from .stage_apply import supplier_index
from .template_facts import ProcessRawFacts, ReferenceCatalog

Row = Dict[str, Any]


def _active_refs(identities) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The ref of each entity among the active ``identities``, by entity key, and the key each of those refs names;
    an entity has at most one active identity."""
    refs = {row["entity_key"]: row["ref"] for row in identities}
    return refs, {ref: key for key, ref in refs.items()}


@dataclass(frozen=True)
class RouteOutsourcing:
    """The outsourcing catalogs route plans read: ``references`` holds those catalogs by table, ``suppliers`` the
    supplier rows by id with their inactive reasons (``stage_apply.supplier_index``), ``supplier_refs`` each supplier's
    active ref and ``supplier_keys`` the supplier each of those refs names."""

    references: Dict[str, List[Row]]
    suppliers: Dict[str, Row]
    supplier_refs: Dict[str, str]
    supplier_keys: Dict[str, str]


class ProcessRouteFacts:
    def __init__(self, rows: ProcessRawFacts, op_types: ReferenceCatalog,
                 read_outsourcing: Callable[[], ReferenceCatalog]):
        """``rows`` are a scope's template rows and ``op_types`` its op-type catalog; ``read_outsourcing`` returns its
        outsourcing catalog, called the first time a plan needs it."""
        self.op_types = op_types.references["OpTypes"]
        self._read_outsourcing = read_outsourcing
        self.operations = defaultdict(list)
        self.group_members = defaultdict(list)
        for row in rows.operations:
            self.operations[row["part_no"]].append(row)
            if row["ext_group_id"] is not None and row["status"] == "active":
                self.group_members[row["ext_group_id"]].append(row)
        self.groups = defaultdict(list)
        self.groups_by_id = {}
        for row in rows.groups:
            self.groups[row["part_no"]].append(row)
            self.groups_by_id[row["group_id"]] = row
        self.type_names = {row["op_type_id"]: row["name"] for row in self.op_types}
        self.op_type_refs, self.op_type_keys = _active_refs(op_types.identities)
        # Each external group's projection with its active members, made once for every plan that shows the group.
        self._group_projections: Dict[str, Row] = {}

    def template(self, part_no) -> Tuple[List[Row], List[Row]]:
        """Part ``part_no``'s operations, active and deleted, and its external groups, which a route plan compares a
        route with; the form and the route file select a template this one way."""
        return self.operations[part_no], self.groups[part_no]

    @cached_property
    def outsourcing(self) -> RouteOutsourcing:
        """The outsourcing catalogs, read the first time a plan needs one of their rows."""
        catalog = self._read_outsourcing()
        refs, keys = _active_refs(catalog.identities)
        return RouteOutsourcing(catalog.references, supplier_index(catalog.references), refs, keys)

    @cached_property
    def capability_pairs(self) -> Set[Tuple[str, str]]:
        """The active suppliers' (supplier, op type) capability pairs
        (``resource_capabilities.active_capability_pairs``), built the first time a supplier suggestion or a default
        segment needs them and shared by both."""
        references = self.outsourcing.references
        return active_capability_pairs(references["Suppliers"], references["WorkbenchSupplierOpTypes"])

    @cached_property
    def default_catalog(self):
        """``group_defaults.default_catalog`` of these catalogs, with ``capability_pairs``, built by the first plan
        that has an outsourcing candidate and shared by every later one."""
        outsourcing = self.outsourcing
        return group_defaults.default_catalog(outsourcing.suppliers, self.capability_pairs,
                                              outsourcing.references["WorkbenchOpTypePolicies"])

    def supplier(self, supplier_id) -> Union[Tuple[None, None], Tuple[str, Row]]:
        """The active ref and the row of supplier ``supplier_id``, both ``None`` for a row naming no supplier, which
        reads no catalog. A supplier column's foreign key keeps the row it names, and the row's identity triggers
        keep its active ref."""
        if supplier_id is None:
            return None, None
        outsourcing = self.outsourcing
        return outsourcing.supplier_refs[supplier_id], outsourcing.suppliers[supplier_id]

    def group_projection(self, group_id) -> Row:
        """``project_group`` of external group ``group_id`` with its active members, projected once and shared by the
        retained operations that show its cycle and the plans that discard it."""
        if group_id not in self._group_projections:
            group = self.groups_by_id[group_id]
            ref, supplier = self.supplier(group["supplier_id"])
            self._group_projections[group_id] = project_group(
                {**group, **supplier_columns(supplier, ref)},
                external_group_issues(group, self.group_members[group_id]),
            )
        return self._group_projections[group_id]
