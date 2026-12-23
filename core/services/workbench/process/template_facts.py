"""The prepared shapes of one snapshot's process-template facts, all built from ``ProcessFactScope`` rows.

``ProcessRawFacts`` is the template rows (each carrying its own active ``ref``/``revision``); ``PartWorkflows`` is their
parts' workflows from the persisted confirmation stamps alone; a ``ReferenceCatalog`` is one tier of the shared
dictionaries those rows name, the op types or the outsourcing catalogs; ``ProcessWorkflowFacts`` adds the supplier and
external-group source rules to ``PartWorkflows``.
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping

from core.services.process.template_source import TemplateSourceFacts
from core.services.process.workflow_state import project_operation_confirmation, project_part_workflow

Row = Dict[str, Any]


@dataclass(frozen=True)
class ProcessRawFacts:
    """Parts, all their operations (active and deleted) and external groups."""

    parts: List[Row]
    operations: List[Row]
    groups: List[Row]


@dataclass(frozen=True)
class PartWorkflow:
    """A part's stage workflow and the confirmations of every one of its operations, by operation id."""

    workflow: Row
    confirmations: Dict[int, Row]


@dataclass(frozen=True)
class PartWorkflows:
    """Every part's stage workflow and operation confirmations, read from the persisted stamps alone."""

    parts: Dict[str, PartWorkflow]

    def confirmation(self, operation: Mapping[str, Any]) -> Row:
        return self.parts[operation["part_no"]].confirmations[operation["id"]]


@dataclass(frozen=True)
class ProcessWorkflowFacts(PartWorkflows):
    """The workflows with the supplier and external-group source rules their operations are judged by."""

    source_facts: TemplateSourceFacts


@dataclass(frozen=True)
class ReferenceCatalog:
    """One tier of the shared dictionaries: its rows by table, and the active identity rows naming its entities."""

    references: Dict[str, List[Row]]
    identities: List[Row]


def part_workflows(rows: ProcessRawFacts) -> PartWorkflows:
    """The workflows of ``rows``' parts; no catalog is read."""
    by_part = defaultdict(list)
    for op in rows.operations:
        by_part[op["part_no"]].append(op)
    parts = {}
    for part in rows.parts:
        operations = by_part[part["part_no"]]
        parts[part["part_no"]] = PartWorkflow(
            project_part_workflow(part),
            {op["id"]: project_operation_confirmation(op) for op in operations},
        )
    return PartWorkflows(parts)


def workflow_facts(rows: ProcessRawFacts, suppliers: Mapping[str, List[Row]]) -> ProcessWorkflowFacts:
    """Source rules and workflow of ``rows``' parts; ``suppliers`` holds the Suppliers, WorkbenchSupplierOpTypes
    and WorkbenchSupplierProfiles rows those rules read."""
    active = [op for op in rows.operations if op["status"] == "active"]
    source_facts = TemplateSourceFacts(
        active,
        rows.groups,
        suppliers["Suppliers"],
        suppliers["WorkbenchSupplierOpTypes"],
        suppliers["WorkbenchSupplierProfiles"],
    )
    return ProcessWorkflowFacts(parts=part_workflows(rows).parts, source_facts=source_facts)
