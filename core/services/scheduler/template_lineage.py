"""Shared template/instance copies; origin evidence never uses heuristic matches.

The repository reads identity rows and appends origin records. Fixed source preparation
and newly inserted birth origins belong to this caller's transaction.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, cast

from core.models.workbench_template_lineage import instance_copy_payload, template_copy_payload
from data.repositories.batch_external_context_repo import BatchExternalContextRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository


def _admit_template_row(row, entities):
    identity = entities[("template_operation", str(row["id"]))]
    return dict(
        row,
        template_operation_ref=identity["ref"],
        template_revision=identity["revision"],
    )


def _entity_facts(facts):
    return {(row["kind"], row["entity_key"]): row for row in facts["WorkbenchEntityRefs"] if row["active"]}


def _template_context(template, groups, entities):
    if template["source"] != "external":
        return None
    group_id = template["ext_group_id"]
    if group_id is None:
        return {
            "part_no": template["part_no"],
            "sequence": template["seq"],
            "template_operation_id": template["id"],
            "template_status": template["status"],
            "group_id": None,
            "start_sequence": None,
            "end_sequence": None,
            "merge_mode": None,
            "total_us": None,
            "supplier_id": None,
            "group_ref": None,
            "template_operation_ref": template["template_operation_ref"],
        }
    group = groups[group_id]
    group_entity = entities[("template_external_group", group_id)]
    return {
        "part_no": template["part_no"],
        "sequence": template["seq"],
        "template_operation_id": template["id"],
        "template_status": template["status"],
        "group_id": group_id,
        "start_sequence": group["start_seq"],
        "end_sequence": group["end_seq"],
        "merge_mode": group["merge_mode"],
        "total_us": group["total_us"],
        "supplier_id": group["supplier_id"],
        "group_ref": group_entity["ref"],
        "template_operation_ref": template["template_operation_ref"],
    }


@dataclass(frozen=True)
class _PreparedTemplate:
    row: dict
    context: Optional[dict]


@dataclass(frozen=True)
class _PreparedInstance:
    row: dict
    context: Optional[dict]
    origin: dict
    source_eligible: bool


@dataclass(frozen=True)
class TemplateCopyTarget:
    """One batch of a template copy: the prepared template rows it receives and, by template operation ref, the
    ``(machine_id, operator_id)`` a new operation keeps; an operation absent from ``resources`` gets neither."""

    batch_id: str
    prepared: Sequence[_PreparedTemplate]
    resources: Mapping[str, Tuple[Optional[str], Optional[str]]] = field(default_factory=dict)


class TemplateLineageWriter:
    def __init__(self, conn):
        self.conn = conn
        self.repo = WorkbenchTemplateLineageRepository(conn)
        self.identities = WorkbenchPlanIdentityRepository(conn)
        self.contexts = BatchExternalContextRepository(conn)

    def require_ready(self):
        if not self.conn.in_transaction:
            raise RuntimeError("Template lineage writes require a caller transaction.")

    def prepare_templates(self, rows, *, facts, groups):
        """Capture fixed raw templates once from the caller's selected rows and groups."""
        entities = _entity_facts(facts)
        prepared = []
        for row in rows:
            template = _admit_template_row(row, entities)
            prepared.append(_PreparedTemplate(template, _template_context(template, groups, entities)))
        return prepared

    def copy_prepared_templates(self, targets: Sequence[TemplateCopyTarget]) -> Dict[str, Dict[str, int]]:
        """Insert every target's new operations in one ``insert_instances`` call and read their permanent refs once,
        then write each one's frozen external context and birth origin. Returns, per batch, the new operation id by
        template operation ref."""
        self.require_ready()
        pending = [(target, prepared) for target in targets for prepared in target.prepared]
        op_ids = self.repo.insert_instances(
            [
                template_copy_payload(
                    prepared.row,
                    target.batch_id,
                    *target.resources.get(prepared.row["template_operation_ref"], (None, None)),
                )
                for target, prepared in pending
            ]
        )
        refs_by_id = self.identities.operation_refs_by_ids(op_ids)
        copied: Dict[str, Dict[str, int]] = {target.batch_id: {} for target in targets}
        for (target, prepared), op_id in zip(pending, op_ids):
            template = prepared.row
            if template["source"] == "external":
                self.contexts.insert_template_context(op_id, cast(dict, prepared.context))
            self.repo.append_origin(
                refs_by_id[op_id],
                template["template_operation_ref"],
                template["template_revision"],
                source_eligible=True,
            )
            copied[target.batch_id][template["template_operation_ref"]] = op_id
        return copied

    def prepare_instances(self, rows, *, facts):
        """Capture source contexts and lineage together, before any source write. Every batch operation is born
        of a template or instance copy, so each one has its origin."""
        operation_refs = facts["operation_refs"]
        refs = [operation_refs[row["id"]] for row in rows]
        contexts = {row["operation_id"]: row for row in facts["BatchExternalContexts"]}
        origins = {row["operation_ref"]: row for row in self.repo.origin_rows(refs)}
        return [
            _PreparedInstance(
                row,
                contexts[row["id"]] if row["source"] == "external" else None,
                origin,
                bool(origin["source_eligible"]) and not origin["instance_modified"],
            )
            for row, ref in zip(rows, refs)
            for origin in (origins[ref],)
        ]

    def copy_prepared_instances_many(
        self, targets: Sequence[Tuple[str, Sequence[_PreparedInstance]]]
    ) -> Dict[str, List[int]]:
        """Insert every target batch's copied operations in one ``insert_instances`` call and read their permanent
        refs once, then write each operation's frozen external context and birth origin."""
        self.require_ready()
        pending = [(batch_id, prepared) for batch_id, rows in targets for prepared in rows]
        op_ids = self.repo.insert_instances(
            [instance_copy_payload(prepared.row, batch_id) for batch_id, prepared in pending]
        )
        refs_by_id = self.identities.operation_refs_by_ids(op_ids)
        copied: Dict[str, List[int]] = {batch_id: [] for batch_id, _rows in targets}
        for (batch_id, prepared), op_id in zip(pending, op_ids):
            original = prepared.row
            if original["source"] == "external":
                self.contexts.copy_captured(cast(dict, prepared.context), op_id)
            origin = prepared.origin
            # A polluted origin stays polluted on the copy: the copy's eligibility folds in the source's.
            self.repo.append_origin(
                refs_by_id[op_id],
                origin["template_operation_ref"],
                origin["template_revision"],
                source_eligible=prepared.source_eligible,
            )
            copied[batch_id].append(op_id)
        return copied
