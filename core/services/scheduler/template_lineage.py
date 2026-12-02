"""Shared template/instance copies; origin evidence never uses heuristic matches.

The repository reads identity rows and appends origin records. Fixed source preparation
and newly inserted birth origins belong to this caller's transaction.
"""

from dataclasses import dataclass
from typing import Optional, cast

from core.models.workbench_template_lineage import copy_payload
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
            "total_days": None,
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
        "total_days": group["total_days"],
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
    origin: Optional[dict]
    source_eligible: bool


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

    def copy_prepared_templates(self, batch_id, prepared_rows) -> None:
        self.require_ready()
        if not prepared_rows:
            return
        op_ids = self.repo.insert_instances(
            [copy_payload(prepared.row, batch_id, from_template=True) for prepared in prepared_rows]
        )
        refs_by_id = self.identities.operation_refs_by_ids(op_ids)
        for prepared, op_id in zip(prepared_rows, op_ids):
            template = prepared.row
            if template["source"] == "external":
                self.contexts.insert_template_context(op_id, cast(dict, prepared.context))
            self.repo.append_origin(
                refs_by_id[op_id],
                template["template_operation_ref"],
                template["template_revision"],
                source_eligible=True,
            )

    def prepare_instances(self, rows, *, facts):
        """Capture source contexts and lineage together, before any source write."""
        operation_refs = facts["operation_refs"]
        refs = [operation_refs[row["id"]] for row in rows]
        contexts = {row["operation_id"]: row for row in facts["BatchExternalContexts"]}
        origins = {row["operation_ref"]: row for row in self.repo.origin_rows(refs)}
        return [
            _PreparedInstance(
                row,
                contexts[row["id"]] if row["source"] == "external" else None,
                origin,
                bool(origin["source_eligible"]) and not origin["instance_modified"] if origin is not None else True,
            )
            for row, ref in zip(rows, refs)
            for origin in (origins.get(ref),)
        ]

    def copy_prepared_instances(self, batch_id, prepared_rows):
        """batch_id is a copy of the source batch in this transaction, so both share one part identity."""
        self.require_ready()
        if not prepared_rows:
            return []
        op_ids = self.repo.insert_instances(
            [copy_payload(prepared.row, batch_id, from_template=False) for prepared in prepared_rows]
        )
        origin_op_ids = [op_id for prepared, op_id in zip(prepared_rows, op_ids) if prepared.origin is not None]
        refs_by_id = self.identities.operation_refs_by_ids(origin_op_ids)
        for prepared, op_id in zip(prepared_rows, op_ids):
            original = prepared.row
            if original["source"] == "external":
                self.contexts.copy_captured(cast(dict, prepared.context), op_id)
            origin = prepared.origin
            # Known but polluted origins remain known and polluted after copying.
            if origin is not None:
                self.repo.append_origin(
                    refs_by_id[op_id],
                    origin["template_operation_ref"],
                    origin["template_revision"],
                    source_eligible=prepared.source_eligible,
                )
        return op_ids
