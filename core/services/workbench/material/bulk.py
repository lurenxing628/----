"""Private atomic bulk deletion, without HTTP or token persistence.

preview_delete(refs, *, scope) -> MaterialPreview is read-only inside the
caller's read snapshot transaction. refs is the explicit ordered selection
(including hidden selected rows); scope is the viewed list's validated
MaterialPageRequest, filter context and never an instruction to expand that
selection. No writes or reference repair occur.

confirm_delete(preview) -> WorkbenchCommandOutcome. Call inside
WorkbenchCommandService.execute.mutate after the outer guard validates the
temporary preview/write context. Set normalized_input={"preview_ref": ref}. The
original frozen preview must come from that context, not from a browser DTO.
Confirmation rebuilds every row of the preview's own request before any delete.
The outer command transaction rolls back the whole batch if a domain operation fails.
"""

from __future__ import annotations

from dataclasses import asdict

from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_material_file import (
    MaterialPreview,
    normalize_refs,
    preview_row,
    wire_scope,
)
from core.models.workbench_resource_action import reject_action_row
from data.repositories.workbench_material_file_repo import WorkbenchMaterialFileRepository

from .service import PreparedMaterialChange, WorkbenchMaterialService, material_action_policy


def full_material_snapshot(captured, identity: WorkbenchEntityIdentity):
    return {
        "identity": asdict(identity),
        "material": captured["materials"][identity.entity_key],
        "requirements": captured["requirements"].get(identity.entity_key, []),
    }


class WorkbenchMaterialBulkService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.adapter = WorkbenchMaterialService(conn, logger=logger)
        self.repo = WorkbenchMaterialFileRepository(conn, logger=logger)

    def preview_delete(self, refs, *, scope):
        if not self.conn.in_transaction:
            raise RuntimeError("物料批量删除预检必须在外层读快照事务中执行。")
        request = {"refs": normalize_refs(refs), "scope": wire_scope(scope)}
        preview, _ = self._prepare_delete(request)
        return preview

    def _prepare_delete(self, request):
        """The preview rows and, beside each, the prepared delete change its confirmation writes."""
        captured = self.repo.capture_by_refs(request["refs"])
        by_ref = {row["ref"]: row for row in captured["materials"].values()}
        planned = [self._delete_row(index, ref, captured, by_ref) for index, ref in enumerate(request["refs"], 1)]
        return MaterialPreview.build("material.bulk_delete", request, [row for row, _change in planned]), planned

    def _delete_row(self, number, ref, captured, by_ref):
        row = preview_row(number, action="delete", normalized={})
        row["entity_ref"] = ref
        raw = by_ref.get(ref)
        if raw is None:
            reject_action_row(row, "这条物料记录已失效，请重新选择。", field="entity_ref", code="entity_not_found")
            return row, None
        identity = WorkbenchEntityIdentity(raw["ref"], "material", raw["material_id"], raw["revision"], True)
        row["business_code"] = identity.entity_key
        row["expected"] = full_material_snapshot(captured, identity)
        _, capabilities, blocked = material_action_policy(row["expected"]["material"]["requirement_count"])
        if not capabilities["material.delete"]:
            reject_action_row(row, blocked[0]["message"], field="entity_ref", code=blocked[0]["code"])
            return row, None
        row["result"] = "delete"
        return row, PreparedMaterialChange("delete", identity, identity.entity_key, {})

    def confirm_delete(self, preview):
        if not self.conn.in_transaction:
            raise RuntimeError("批量删除必须在外层工作台写事务中执行。")
        current, planned = self._prepare_delete(preview.as_dict()["request"])
        preview.check_current(current)
        outcomes = self.adapter.apply_prepared_many([change for _row, change in planned])
        results = [
            {"row": row["row"], "result": outcome.result, **outcome.data}
            for (row, _change), outcome in zip(planned, outcomes)
        ]
        return WorkbenchCommandOutcome("committed", {"rows": results, "deleted_count": len(results)})
