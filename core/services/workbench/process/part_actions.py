"""Part create/delete actions inside the caller's command and receipt transaction.

prepare_create(payload) -> Part admits a new part number; new_part(payload, route_parsed=...) is the part of a
create payload whose number its caller has already admitted.
apply_create(part) -> WorkbenchCommandOutcome persists the prepared part.
preview_delete(refs, *, scope) -> PartDeletePreview is read-only inside the
caller's read snapshot; scope is the viewed list's validated ProcessTablePageRequest.
confirm_delete(preview) -> WorkbenchCommandOutcome rechecks the preview's whole
selection before mutation. A one-ref selection is single-part deletion.
scope binds the original filters but never expands or trims explicit refs.

The host retains the original preview server-side and validates its write token.
Use the normalized create input / {"preview_ref": ref} for command replay.
apply_create and confirm_delete require the host's BEGIN IMMEDIATE transaction,
which rolls back all writes if any check or mutation fails.
"""

from core.errors import BusinessError, ErrorCode
from core.models.part import Part
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_process_actions import PartDeletePreview, process_part_refs
from core.models.workbench_process_table_query import wire_process_scope
from core.models.workbench_resource_action import action_row, reject_action_row
from core.services.process.workflow_state import project_part_workflow
from data.repositories.part_repo import PartRepository
from data.repositories.workbench_process_part_facts_repo import WorkbenchProcessPartFactsRepository


def new_part(payload, *, route_parsed) -> Part:
    """The part a normalized create ``payload`` describes, whose route is parsed (``yes``) or not (``no``); the caller
    has admitted its part number as new."""
    return Part(payload["business_code"], payload["label"], payload["route_raw"], route_parsed, payload["remark"])


class WorkbenchProcessPartActionService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.facts = WorkbenchProcessPartFactsRepository(conn, logger=logger)

    def _require_transaction(self):
        if not self.conn.in_transaction:
            raise RuntimeError("零件保存、删除和删除预检必须在外层工作台事务中执行。")

    def prepare_create(self, payload):
        if PartRepository(self.conn).exists(payload["business_code"]):
            raise BusinessError(
                ErrorCode.PART_ALREADY_EXISTS,
                "图号“{}”已存在，这次没有保存。请改用别的图号，或去修改已有的那个零件。".format(
                    payload["business_code"]
                ),
            )
        return new_part(payload, route_parsed="no")

    def apply_create(self, part):
        """Persist the prepared initial fields, including an imported route state.

        The new part has no operation yet; its ref comes from the Parts identity trigger.
        """
        self._require_transaction()
        ref = PartRepository(self.conn).create(part)
        workflow = project_part_workflow(
            {
                "route_confirmed_at": None,
                "source_confirmed_at": None,
                "hours_confirmed_at": None,
            }
        )
        return WorkbenchCommandOutcome(
            "committed",
            {"entity_ref": ref, "business_code": part.part_no, "workflow": workflow},
        )

    def preview_delete(self, refs, *, scope):
        self._require_transaction()
        request = {"refs": process_part_refs(refs), "scope": wire_process_scope(scope)}
        preview, _ = self._prepare_delete(request)
        return preview

    def _prepare_delete(self, request):
        captured = self.facts.capture(request["refs"])
        rows = [self._delete_row(number, ref, captured) for number, ref in enumerate(request["refs"], 1)]
        return PartDeletePreview.build("part.bulk_delete", request, rows), rows

    def _delete_row(self, number, ref, captured):
        row = action_row(number, action="delete")
        row.update(entity_ref=ref, input={})
        expected = captured.get(ref)
        if expected is None:
            reject_action_row(row, "零件已不存在，请返回列表重新选择。", field="entity_ref", code="entity_not_found")
            return row
        part = expected["part"]
        row["business_code"] = part["part_no"]
        row.update(
            expected=expected,
            reference_count=len(expected["batches"]),
            before={
                "business_code": part["part_no"],
                "label": part["part_name"],
                "route_raw": part["route_raw"],
                "route_parsed": part["route_parsed"],
                "remark": part["remark"],
                "operation_count": len(expected["operations"]),
                "external_group_count": len(expected["groups"]),
            },
        )
        if expected["batches"]:
            reject_action_row(row, "该零件已被批次使用，不能删除。", field="entity_ref", code="constraint_conflict")
        else:
            row["result"] = "delete"
        return row

    def confirm_delete(self, preview):
        self._require_transaction()
        current, rows = self._prepare_delete(preview.as_dict()["request"])
        preview.check_current(current)
        results = []
        repo = PartRepository(self.conn)
        for row in rows:
            repo.delete(row["business_code"])
            results.append(
                {
                    "row": row["row"],
                    "result": "committed",
                    "entity_ref": row["entity_ref"],
                    "business_code": row["business_code"],
                }
            )
        return WorkbenchCommandOutcome("committed", {"rows": results, "deleted_count": len(results)})
