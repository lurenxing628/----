"""Explicit-ref atomic deletion. Historical authorization/calendar rows block it."""

from datetime import datetime
from typing import List, Union, cast

from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import (
    action_row,
    check_category,
    reject_action_row,
    resource_refs,
    wire_resource_scope,
)

from .entities import WorkbenchResourceService
from .file_projection import flat_resource, reference_count
from .queries import WorkbenchResourceQueryService
from .states import ResourceChange
from .suppliers import WorkbenchSupplierService


class WorkbenchResourceBulkService:
    def __init__(self, conn, kind, logger=None, reader=None):
        self.conn, self.kind = conn, kind
        self.reader = reader if reader is not None else WorkbenchResourceQueryService(conn, kind, logger)
        self.adapter = cast(Union[WorkbenchResourceService, WorkbenchSupplierService], self.reader.domain)

    def preview_delete(self, refs, *, scope):
        """Preview inside the caller's read snapshot; scope is the viewed list's validated request."""
        request = {"refs": resource_refs(refs), "scope": wire_resource_scope(scope)}
        return self._prepare_delete(request)[0]

    def _prepare_delete(self, request):
        preparation = self.reader.preparation(refs=request["refs"], machine_authorizations=(self.kind == "machine"))
        identities = [preparation.find_by_ref(self.kind, ref) for ref in request["refs"]]
        codes = [identity.entity_key for identity in identities if identity is not None]
        states = preparation.states(self.kind, codes)
        planned = [
            self._row(number, ref, identity, request["scope"], preparation, states)
            for number, (ref, identity) in enumerate(zip(request["refs"], identities), 1)
        ]
        if isinstance(self.adapter, WorkbenchSupplierService):
            self.adapter.reject_if_exhausts_available(planned, field="entity_ref")
        rows = [row for row, _change in planned]
        return AtomicActionPreview.build(self.kind + ".bulk_delete", request, rows), [
            change for _row, change in planned
        ]

    def _row(self, number, ref, identity, scope, preparation, states):
        row = action_row(number, action="delete")
        row.update(entity_ref=ref, input={})
        change = None
        try:
            if identity is None:
                raise WorkbenchCommandRejected("entity_not_found", "这条资源已经删除了，请刷新后重新选择。", 404)
            code = identity.entity_key
            row["business_code"] = code
            expected = {"state": states[code]}
            authorizations = preparation.authorizations(self.kind, code) if self.kind in ("machine", "operator") else ()
            row.update(
                expected=expected,
                before=flat_resource(self.kind, identity, preparation.export_state(self.kind, code), authorizations),
                reference_count=reference_count(self.kind, states[code]),
            )
            check_category(self.kind, row["before"], scope["category"])
            if isinstance(self.adapter, WorkbenchSupplierService):
                change = self.adapter.prepare_delete(states[code], preparation)
            else:
                change = self.adapter.prepare("delete", {}, states[code], preparation)
            row["result"] = "delete"
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), code=exc.code, field="entity_ref")
        return row, change

    def confirm_delete(self, preview, *, now: datetime):
        if not self.conn.in_transaction:
            raise RuntimeError("批量删除必须在外层工作台写事务中执行。")
        current, changes = self._prepare_delete(preview.as_dict()["request"])
        body = preview.check_current(current)
        # check_current 拒收含被拒行的预检，而只有被拒行没有变更：走到这里每一行都带着它的变更。
        outcomes = self.adapter.apply_prepared_many(cast(List[ResourceChange], changes), now=now)
        results = [
            {"row": row["row"], "result": outcome.result, **outcome.data}
            for row, outcome in zip(body["rows"], outcomes)
        ]
        return WorkbenchCommandOutcome("committed", {"rows": results, "deleted_count": len(results)})
