"""Hours-file domain operations; the coordinator owns file/scope/snapshot and transaction binding.

The coordinator re-previews identical rows against the current closure of the
file's parts under its outer BEGIN IMMEDIATE transaction before calling apply_rows.
Workflow stamps are settled once for all affected parts after writing facts.
"""

from datetime import datetime

from core.services.process.workflow_settlement import settle_part_workflows

from .file_hours_preview import HoursFilePreview
from .scope import ProcessFactScope
from .stage_apply import apply_prepared_hours


class ProcessHoursFileOperations:
    def __init__(self, conn):
        self.conn = conn

    def preview_rows(self, decoded_rows, scope: ProcessFactScope, target_ref):
        """The rows, the public extra, no shared-dictionary references (hours never read shared dictionaries) and
        what ``apply_rows`` writes: the located operations and changed merged-group cycles."""
        rows, extra, applied = HoursFilePreview(scope.raw_facts(), target_ref).build(decoded_rows)
        return rows, extra, None, applied

    def apply_rows(self, applied, *, now: datetime):
        """Write each part's already-diffed operation changes once and changed merged-group cycles from
        ``preview_rows``, then settle workflow stamps once for all affected parts."""
        located, group_updates = applied
        results, affected = [], set()
        op_changes = []
        touched_parts = {group["part_no"] for group, _days in group_updates}
        for row, operation in located:
            op_diff = {
                ("ext_days" if field == "external_days" else field): change["after"]
                for field, change in row["changes"].items()
                if field != "group_total_days"
            }
            if op_diff:
                op_changes.append((operation["id"], op_diff))
                touched_parts.add(operation["part_no"])
            affected.add(row["entity_ref"])
            results.append({"row": row["row"], "result": "committed" if row["result"] == "update" else "unchanged",
                            "entity_ref": row["entity_ref"], "business_code": row["business_code"],
                            "sequence": row["sequence"]})
        apply_prepared_hours(self.conn, op_changes, group_updates)
        settle_part_workflows(self.conn, touched_parts, now=now)
        return results, sorted(affected)
