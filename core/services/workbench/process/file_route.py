"""Atomic route-file domain operations, subordinate to the file coordinator.

preview_rows consumes admitted route-file rows and an explicit ProcessFactScope inside the coordinator's
read snapshot, planning every route a row saves, and hands each row over with its plan. The
coordinator binds the retained source, scope, target and the facts the preview read, then compares
the entire AtomicActionPreview document again under its outer BEGIN IMMEDIATE transaction before
calling apply_rows with the rows and plans of that second preview. Neither method owns the caller's
transaction, receipt, file token or public stage DTO. Affected part refs include unchanged rows for
the coordinator's read refresh.
"""

from typing import List, Optional

from data.repositories.part_repo import PartRepository

from .file_route_preview import RouteFilePreview, RouteFileRow
from .part_actions import new_part
from .route_plan import RoutePlan, apply_route_plan, confirm_route_plan
from .scope import ProcessFactScope


class ProcessRouteFileOperations:
    def __init__(self, conn):
        self.conn = conn

    def preview_rows(self, file_rows: List[RouteFileRow], scope: ProcessFactScope, target_ref):
        """The rows, the public extra, the referenced shared-dictionary subset (``None`` when no route is saved) and
        what ``apply_rows`` writes: each row with the plan of the new route it saves, ``None`` for a row saving none.
        A file that saves no new route depends on its parts' closure only."""
        preview = RouteFilePreview(scope, target_ref)
        planned = [preview.row(file_row) for file_row in file_rows]
        plans = [plan for _row, plan in planned if plan is not None]
        extra = {"affected_groups": preview.affected_groups(plans), "zero_review_required": False}
        return [row for row, _plan in planned], extra, preview.shared_references(plans), planned

    def apply_rows(self, planned, *, confirmed_at):
        """Write each ``planned`` row with its plan (``RouteFilePreview.row``); every row whose route is saved is
        confirmed with ``confirmed_at``, the command's one stamp. A row that creates a part names a number the preview
        found among none of the closure's parts."""
        results, affected_refs = [], set()
        for row, plan in planned:
            result = self._apply_row(row, plan, confirmed_at)
            results.append(result)
            affected_refs.add(result["entity_ref"])
        return results, sorted(affected_refs)

    def _apply_row(self, row, plan: Optional[RoutePlan], confirmed_at):
        fields = {}
        if row["action"] == "create":
            part = new_part(row["input"], route_parsed="no" if plan is None else "yes")
            ref = PartRepository(self.conn).create(part)
        else:
            ref = row["entity_ref"]
            fields = self._text_fields(row)
        if plan is not None:
            apply_route_plan(self.conn, row["business_code"], plan, part_fields=fields)
            confirm_route_plan(self.conn, row["business_code"], plan, confirmed_at=confirmed_at)
        elif fields:
            PartRepository(self.conn).update(row["business_code"], fields)
        return {
            "row": row["row"],
            "result": "unchanged" if row["result"] == "unchanged" else "committed",
            "entity_ref": ref,
            "business_code": row["business_code"],
        }

    @staticmethod
    def _text_fields(row):
        columns = {"label": "part_name", "remark": "remark"}
        return {column: row["after"][key] for key, column in columns.items() if key in row["changes"]}
