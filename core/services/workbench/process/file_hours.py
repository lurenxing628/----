"""Hours-file domain operations; the coordinator owns file/scope/snapshot and transaction binding.

The coordinator re-previews identical rows against the current closure of the
file's parts under its outer BEGIN IMMEDIATE transaction before calling apply_rows.
This layer never records or refreshes process-stage confirmations.
"""

from core.services.process.template_hours import ProcessTemplateHours

from .file_hours_preview import HoursFilePreview
from .scope import ProcessFactScope
from .stage_apply import revise_group_cycles


class ProcessHoursFileOperations:
    def __init__(self, conn):
        self.conn = conn

    def preview_rows(self, decoded_rows, scope: ProcessFactScope, target_ref):
        """The rows, the public extra, no shared-dictionary references (hours never read shared dictionaries) and
        what ``apply_rows`` writes: the located operations and changed merged-group cycles."""
        rows, extra, applied = HoursFilePreview(scope.raw_facts(), target_ref).build(decoded_rows)
        return rows, extra, None, applied

    def apply_rows(self, applied):
        """Write each part's already-diffed operation changes once and changed merged-group cycles from ``preview_rows``."""
        located, group_updates = applied
        hours = ProcessTemplateHours(self.conn)
        results, affected = [], set()
        changes_by_part = {}
        for row, operation in located:
            op_diff = {
                ("ext_days" if field == "external_days" else field): change["after"]
                for field, change in row["changes"].items()
                if field != "group_total_days"
            }
            if op_diff:
                changes_by_part.setdefault(operation["part_no"], []).append((operation["id"], op_diff))
            affected.add(row["entity_ref"])
            results.append({"row": row["row"], "result": "committed" if row["result"] == "update" else "unchanged",
                            "entity_ref": row["entity_ref"], "business_code": row["business_code"],
                            "sequence": row["sequence"]})
        for part_no, op_changes in changes_by_part.items():
            hours.apply_part_changes(part_no, op_changes)
        revise_group_cycles(self.conn, group_updates, already_reset_parts=changes_by_part)
        return results, sorted(affected)
