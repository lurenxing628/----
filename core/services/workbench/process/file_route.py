"""Atomic route-file domain operations, subordinate to the file coordinator.

preview_rows consumes admitted route-file rows and an explicit ProcessFactScope inside the coordinator's
read snapshot, planning every route a row saves, and hands each row over with its plan. The
coordinator binds the retained source, scope, target and the facts the preview read, then compares
the entire AtomicActionPreview document again under its outer BEGIN IMMEDIATE transaction before
calling apply_rows with the rows and plans of that second preview. Neither method owns the caller's
transaction, receipt, file token or public stage DTO. Affected part refs include unchanged rows for
the coordinator's read refresh.
"""

from datetime import datetime
from typing import List, Optional

from core.services.process.workflow_settlement import settle_part_workflows
from data.repositories.part_repo import PartRepository

from .file_route_preview import RouteFilePreview, RouteFileRow
from .part_actions import new_part
from .route_plan import RoutePlan, apply_route_plan
from .scope import ProcessFactScope


class ProcessRouteFileOperations:
    def __init__(self, conn):
        self.conn = conn

    def preview_rows(self, file_rows: List[RouteFileRow], scope: ProcessFactScope, target_ref):
        """The rows, the public extra, the referenced shared-dictionary subset (``None`` when no route is saved) and
        what ``apply_rows`` writes: each row with the plan of the new route it saves (``None`` for a row saving none)
        and the plan used to build its display summary. A file that saves no new route depends on its parts' closure
        only."""
        preview = RouteFilePreview(scope, target_ref)
        planned = [preview.row(file_row) for file_row in file_rows]
        plans = [plan for _row, plan, _shown_plan in planned if plan is not None]
        extra = {"affected_groups": preview.affected_groups(plans)}
        return [row for row, _plan, _shown_plan in planned], extra, preview.shared_references(plans), planned

    def apply_rows(self, planned, *, now: datetime):
        """Write each ``planned`` row with its plan (``RouteFilePreview.row``), then settle workflow stamps once
        for all parts whose route changed using ``now``."""
        part_repo = PartRepository(self.conn)
        created_refs = part_repo.create_many(
            [
                new_part(row["input"], route_parsed="no" if plan is None else "yes")
                for row, plan, _shown_plan in planned
                if row["action"] == "create"
            ]
        )
        results, affected_refs, touched_parts = [], set(), set()
        for row, plan, _shown_plan in planned:
            result = self._apply_row(part_repo, row, plan, created_refs)
            results.append(result)
            affected_refs.add(result["entity_ref"])
            if plan is not None:
                touched_parts.add(row["business_code"])
        if touched_parts:
            settle_part_workflows(self.conn, touched_parts, now=now)
        return results, sorted(affected_refs)

    def _apply_row(self, part_repo: PartRepository, row, plan: Optional[RoutePlan], created_refs):
        fields = {}
        if row["action"] == "create":
            ref = created_refs[row["business_code"]]
        else:
            ref = row["entity_ref"]
            fields = self._text_fields(row)
        if plan is not None:
            apply_route_plan(self.conn, row["business_code"], plan, part_fields=fields)
        elif fields:
            part_repo.update(row["business_code"], fields)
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
