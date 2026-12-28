"""The prepared shapes of one snapshot's process-template facts, all built from ``ProcessFactScope`` rows.

``ProcessRawFacts`` is the template rows (each carrying its own active ``ref``/``revision``); a ``ReferenceCatalog`` is
one tier of the shared dictionaries those rows name, the op types or the outsourcing catalogs; ``ProcessWorkflowFacts``
holds their parts' workflows from the persisted confirmation stamps alongside the supplier and external-group source
rules their operations are judged by.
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
class ProcessWorkflowFacts:
    """Every part's stage workflow and operation confirmations alongside the supplier and external-group source rules
    their operations are judged by."""

    parts: Dict[str, PartWorkflow]
    source_facts: TemplateSourceFacts


@dataclass(frozen=True)
class ReferenceCatalog:
    """One tier of the shared dictionaries: its rows by table, and the active identity rows naming its entities."""

    references: Dict[str, List[Row]]
    identities: List[Row]


def workflow_facts(rows: ProcessRawFacts, suppliers: Mapping[str, List[Row]]) -> ProcessWorkflowFacts:
    """Source rules and workflow of ``rows``' parts; ``suppliers`` holds the Suppliers and WorkbenchSupplierOpTypes rows
    those rules read."""
    by_part = defaultdict(list)
    active = []
    for op in rows.operations:
        by_part[op["part_no"]].append(op)
        if op["status"] == "active":
            active.append(op)
    parts = {
        part["part_no"]: PartWorkflow(
            project_part_workflow(part),
            {op["id"]: project_operation_confirmation(op) for op in by_part[part["part_no"]]},
        )
        for part in rows.parts
    }
    source_facts = TemplateSourceFacts(
        active,
        rows.groups,
        suppliers["Suppliers"],
        suppliers["WorkbenchSupplierOpTypes"],
    )
    return ProcessWorkflowFacts(parts=parts, source_facts=source_facts)
