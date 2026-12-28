"""The one commit of prepared reports, inside the caller's ordinary command transaction.

Form reports, report-file imports and outsourcing receipts that report with their goods all prepare a
``PreparedReportBatch`` and write it here, under their own command's request key.
"""

from datetime import datetime
from typing import Any, Dict

from core.services.personnel.operator_machine_changes import prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

from .pause_settlement import apply_pause_settlement
from .production_report_prepare import PreparedReportBatch


def commit_prepared_reports(
    conn, prepared: PreparedReportBatch, *, request_key: str, receipt_ref: str, now: datetime
) -> Dict[str, Any]:
    """Write ``prepared`` at commit time ``now`` and return the reports' part of the receipt.

    The batch's machine authorizations go first: the batch found none of the pairs authorized in this same write
    transaction, so they have no current rows and each becomes a new ordinary, non-primary authorization. Then
    the revisions are stamped with ``now``, new reports without a typed number get theirs, every revision is appended
    under ``request_key`` and the allocated numbers are filled into the row results. A batch whose rows are all
    unchanged writes nothing.
    """
    if prepared.machine_grants:
        OperatorMachineService(conn).apply_changes(
            prepare_operator_machine_changes((), {pair: {} for pair in prepared.machine_grants})
        )
    if prepared.appended:
        prepared.materialize(now)
        repo = WorkbenchExecutionReportRepository(conn)
        pending_refs = [
            row["report_ref"] for row in prepared.appended if row["sequence"] == 1 and row["allocate_number"]
        ]
        allocated = dict(zip(pending_refs, repo.allocate_numbers(len(pending_refs))))
        for row in prepared.appended:
            if row["report_ref"] in allocated:
                row["report_no"] = allocated[row["report_ref"]]
        repo.append_many(
            prepared.appended,
            operation_reports=prepared.operation_reports,
            request_key=request_key,
            receipt_ref=receipt_ref,
        )
        apply_pause_settlement(conn, prepared.pause_settlement, now=now)
        for row in prepared.rows:
            if row["report_ref"] in allocated:
                row["report_no"] = allocated[row["report_ref"]]
    # 每行恰有一条结果：没变的记 unchanged，其余各对应一条写入的修订。
    return {
        "rows": prepared.rows,
        "summary": {
            "total": len(prepared.rows),
            "changed": len(prepared.appended),
            "unchanged": len(prepared.rows) - len(prepared.appended),
        },
        "operation_refs": prepared.operation_refs,
        "machine_permissions_added": [
            {"operator_id": operator_id, "machine_id": machine_id}
            for operator_id, machine_id in prepared.machine_grants
        ],
    }
