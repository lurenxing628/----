"""Indexes one snapshot's route plans share: parsing, retained choices, default segments and file application.

Route facts read the op types when they are built, and the outsourcing catalogs (suppliers, their capabilities and
profiles, the op-type policies) only the first time a plan needs one of their rows (``outsourcing``): an outsourced
operation a plan inserts, rebinds or keeps, whose supplier it suggests, judges or still waits for, or an external group
whose supplier a plan shows. Routes of internal work alone, over templates that name no supplier, never read them; the
scope that owns these facts reads them at most once. Which suppliers can take each op type (``availability``) is the
one fact a supplier suggestion, the choice an operation still waits for and a default segment all read; the
default-segment catalog (``default_catalog``) is built only for a default segment, and showing a supplier alone builds
none of them."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable, Dict, List, Mapping, Set, Tuple, Union

from core.services.process.template_source import (
    SupplierAvailability,
    TemplateSourceFacts,
    operation_source_issues,
)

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
    def __init__(
        self,
        rows: ProcessRawFacts,
        op_types: ReferenceCatalog,
        read_outsourcing: Callable[[], ReferenceCatalog],
        availability: SupplierAvailability,
    ):
        """``rows`` are a scope's template rows and ``op_types`` its op-type catalog; ``read_outsourcing`` returns its
        outsourcing catalog, called the first time a plan needs it, and ``availability`` tells which of those
        suppliers can take each op type."""
        self.op_types = op_types.references["OpTypes"]
        self._read_outsourcing = read_outsourcing
        self.availability = availability
        self._rows = rows
        self.operations = defaultdict(list)
        for row in rows.operations:
            self.operations[row["part_no"]].append(row)
        self.groups = defaultdict(list)
        self.groups_by_id = {}
        for row in rows.groups:
            self.groups[row["part_no"]].append(row)
            self.groups_by_id[row["group_id"]] = row
        self.op_type_rows = {row["op_type_id"]: row for row in self.op_types}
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
    def default_catalog(self):
        """``group_defaults.default_catalog`` of these catalogs, judging capability by the (supplier, op type) pairs of
        the suppliers available to take each op type (``availability``), which also suggest a supplier; built by the
        first plan that has an outsourcing candidate and shared by every later one."""
        outsourcing = self.outsourcing
        pairs: Set[Tuple[str, str]] = {
            (supplier, op_type) for op_type, suppliers in self.availability.candidates.items() for supplier in suppliers
        }
        return group_defaults.default_catalog(
            outsourcing.suppliers, pairs, outsourcing.references["WorkbenchOpTypePolicies"]
        )

    @cached_property
    def source_facts(self) -> TemplateSourceFacts:
        """The supplier and external-group source rules of these template rows, built the first time a plan judges a
        stored outsourced operation."""
        references = self.outsourcing.references
        active = [row for row in self._rows.operations if row["status"] == "active"]
        return TemplateSourceFacts(
            active,
            self._rows.groups,
            references["Suppliers"],
            references["WorkbenchSupplierOpTypes"],
            references["WorkbenchSupplierProfiles"],
        )

    def source_issues(self, op: Mapping[str, Any], group) -> List[str]:
        """The source diagnosis of stored operation ``op`` with ``group``, the stored group it keeps (``None`` when it
        keeps none): an outsourced operation by ``source_facts``, which read the outsourcing catalogs, any other by its
        own row and op type alone (``operation_source_issues``), which read none."""
        op_type = None if op["op_type_id"] is None else self.op_type_rows[op["op_type_id"]]
        type_name, category = (None, None) if op_type is None else (op_type["name"], op_type["category"])
        if op["source"] == "external":
            return self.source_facts.issues(op, type_name=type_name, category=category, group=group)
        return operation_source_issues(op, type_name=type_name, category=category)

    def supplier(self, supplier_id) -> Union[Tuple[None, None], Tuple[str, Row]]:
        """The active ref and the row of supplier ``supplier_id``, both ``None`` for a row naming no supplier, which
        reads no catalog. A supplier column's foreign key keeps the row it names, and the row's identity triggers
        keep its active ref."""
        if supplier_id is None:
            return None, None
        outsourcing = self.outsourcing
        return outsourcing.supplier_refs[supplier_id], outsourcing.suppliers[supplier_id]

    def group_projection(self, group_id) -> Row:
        """``project_group`` of external group ``group_id`` with the issues of its active members
        (``TemplateSourceFacts.group_issues``), projected once and shared by the retained operations that show its
        cycle and the plans that discard it."""
        if group_id not in self._group_projections:
            group = self.groups_by_id[group_id]
            ref, supplier = self.supplier(group["supplier_id"])
            self._group_projections[group_id] = project_group(
                {**group, **supplier_columns(supplier, ref)}, self.source_facts.group_issues[group_id]
            )
        return self._group_projections[group_id]
