"""Append-only persistence. Caller must already own the ordinary command transaction."""

import json

from core.models.hours import exact_hours_text, hours_text, stored_hours, sum_hours
from core.models.workbench_execution_input import required_report_fields
from core.shared.strict_json import canonical_json


class WorkbenchExecutionReportRepository:
    def __init__(self, conn):
        self.conn = conn

    def allocate_numbers(self, count):
        if count <= 0:
            return []
        start = self.conn.execute(
            "SELECT next_report_no FROM WorkbenchExecutionLedgerClock WHERE singleton=1"
        ).fetchone()[0]
        self.conn.execute(
            "UPDATE WorkbenchExecutionLedgerClock SET next_report_no=? WHERE singleton=1",
            (start + count,),
        )
        return [f"BG-{number:08d}" for number in range(start, start + count)]

    def _sync_operation_states(self, operation_refs):
        """Reduce each operation's active reports into its one OperationExecutionStates row: one read, one batched upsert."""
        grouped = {ref: [] for ref in operation_refs}
        for row in self.conn.execute(
            """SELECT operation_ref, actual_start, actual_end, completed_quantity, effective_processing_hours,
                      actual_machine_ref, actual_operator_ref
               FROM WorkbenchProductionReports
               WHERE operation_ref IN (SELECT value FROM json_each(?)) AND voided = 0""",
            (json.dumps(list(grouped)),),
        ):
            grouped[row["operation_ref"]].append(row)
        self.conn.executemany(
            """INSERT INTO OperationExecutionStates (
                   operation_ref, active_report_count, known_completed_quantity, unknown_quantity_count,
                   internal_complete_flag, external_complete_flag, any_actual_end,
                   first_actual_start, max_actual_end, known_effective_hours_text, unknown_hour_count
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(operation_ref) DO UPDATE SET
                   active_report_count = excluded.active_report_count,
                   known_completed_quantity = excluded.known_completed_quantity,
                   unknown_quantity_count = excluded.unknown_quantity_count,
                   internal_complete_flag = excluded.internal_complete_flag,
                   external_complete_flag = excluded.external_complete_flag,
                   any_actual_end = excluded.any_actual_end,
                   first_actual_start = excluded.first_actual_start,
                   max_actual_end = excluded.max_actual_end,
                   known_effective_hours_text = excluded.known_effective_hours_text,
                   unknown_hour_count = excluded.unknown_hour_count""",
            [_operation_state(ref, rows) for ref, rows in grouped.items()],
        )

    def append_void(self, fact, *, operation_ref, request_key, receipt_ref):
        if not self.conn.in_transaction:
            raise RuntimeError("Report void persistence requires the outer command transaction.")
        fields = (
            "void_fact_ref",
            "report_ref",
            "original_revision_ref",
            "reason",
            "local_operator",
            "declared_operator",
            "recorded_at",
        )
        self.conn.execute(
            "INSERT INTO WorkbenchProductionReportVoids ("
            + ",".join(fields)
            + ",request_key,receipt_ref) VALUES ("
            + ",".join("?" for _ in fields)
            + ",?,?)",
            [fact[key] for key in fields] + [request_key, receipt_ref],
        )
        self.conn.execute(
            "UPDATE WorkbenchProductionReports SET voided = 1 WHERE report_ref = ?",
            (fact["report_ref"],),
        )
        self._sync_operation_states((operation_ref,))

    def append_many(self, rows, *, request_key, receipt_ref):
        """Write each prepared revision in order, then reduce every touched operation's state once."""
        if not self.conn.in_transaction:
            raise RuntimeError("Report persistence requires the outer command transaction.")
        for row in rows:
            self._write_revision(row, request_key, receipt_ref)
        self._sync_operation_states(row["operation_ref"] for row in rows)

    def _write_revision(self, row, request_key, receipt_ref):
        """Write one revision: its report values go to ``values_json``; its temporary-cover flag has a column of its own
        on the revision and, for the current revision, on the report row that effective-report reads use."""
        values = row["values"]
        hours = values["effective_processing_hours"]
        stored_hours_text = None if hours is None else hours_text(hours)
        cover = int(row["temporary_cover"])
        revision_params = (
            row["revision_ref"],
            row["report_ref"],
            row["sequence"],
            row["previous_revision_ref"],
            row["action"],
            canonical_json(values),
            row["reason"],
            row["local_operator"],
            row["declared_operator"],
            row["revision_at"],
            request_key,
            receipt_ref,
            cover,
        )
        revision_sql = """INSERT INTO WorkbenchProductionReportRevisions
            (revision_ref, report_ref, sequence, previous_revision_ref, action, values_json, reason,
             local_operator, declared_operator, recorded_at, request_key, receipt_ref, temporary_cover)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        if row["sequence"] == 1:
            self.conn.execute(
                """INSERT INTO WorkbenchProductionReports (
                       report_ref, report_no, operation_ref, recorded_against_task_ref,
                       recorded_against_plan_ref, source, recorded_at,
                       current_revision_ref, revision_count, voided,
                       actual_start, actual_end, completed_quantity, effective_processing_hours,
                       actual_machine_ref, actual_operator_ref, remark,
                       current_local_operator, current_declared_operator, temporary_cover
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row["report_ref"],
                    row["report_no"],
                    row["operation_ref"],
                    row["recorded_against_task_ref"],
                    row["recorded_against_plan_ref"],
                    row["source"],
                    row["recorded_at"],
                    row["revision_ref"],
                    values["actual_start"],
                    values["actual_end"],
                    values["completed_quantity"],
                    stored_hours_text,
                    values["actual_machine_ref"],
                    values["actual_operator_ref"],
                    values["remark"],
                    row["local_operator"],
                    row["declared_operator"],
                    cover,
                ),
            )
            self.conn.execute(revision_sql, revision_params)
        else:
            self.conn.execute(revision_sql, revision_params)
            self.conn.execute(
                """UPDATE WorkbenchProductionReports
                   SET current_revision_ref = ?,
                       revision_count = ?,
                       actual_start = ?,
                       actual_end = ?,
                       completed_quantity = ?,
                       effective_processing_hours = ?,
                       actual_machine_ref = ?,
                       actual_operator_ref = ?,
                       remark = ?,
                       temporary_cover = ?
                   WHERE report_ref = ?""",
                (
                    row["revision_ref"],
                    row["sequence"],
                    values["actual_start"],
                    values["actual_end"],
                    values["completed_quantity"],
                    stored_hours_text,
                    values["actual_machine_ref"],
                    values["actual_operator_ref"],
                    values["remark"],
                    cover,
                    row["report_ref"],
                ),
            )


def _operation_state(operation_ref, rows):
    """An operation's state row from its active reports; with none left, every count is 0 and every
    start, end and known-hours value is NULL (unknown), never a zero amount. The internal and external
    completeness flags check ``required_report_fields`` of each source, as ``report_totals`` does."""
    internal, external = required_report_fields("internal"), required_report_fields("external")
    starts = [row["actual_start"] for row in rows if row["actual_start"]]
    ends = [row["actual_end"] for row in rows if row["actual_end"]]
    hours = sum_hours(
        None if row["effective_processing_hours"] is None else stored_hours(row["effective_processing_hours"])
        for row in rows
    )
    return (
        operation_ref,
        len(rows),
        sum(row["completed_quantity"] for row in rows if row["completed_quantity"] is not None),
        sum(row["completed_quantity"] is None for row in rows),
        int(bool(rows) and all(all(row[key] is not None for key in internal) for row in rows)),
        int(bool(rows) and all(all(row[key] is not None for key in external) for row in rows)),
        int(bool(ends)),
        min(starts) if starts else None,
        max(ends) if ends else None,
        None if hours.known is None else exact_hours_text(hours.known),
        hours.unknown,
    )
