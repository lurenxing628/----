"""The scheduler's read-only ledger boundary: its ledger snapshot and the conflict it reports when ledger facts and
schedule rows disagree (``execution_fact_provider.execution_facts_for_plan_rows``)."""

from core.errors import AppError, ErrorCode
from core.services.execution.ledger_reader import ExecutionLedgerReader
from core.services.execution.plan_identity import current_execution_plan


def ledger_unavailable(reason, *, op_id=None) -> AppError:
    """报工记录与排产任务对不上时的排产冲突：``reason`` 是哪一种对不上，``op_id`` 是对不上的那道工序（有时）。"""
    details = {"reason": reason}
    if op_id is not None:
        details["op_id"] = op_id
    return AppError(ErrorCode.SCHEDULE_CONFLICT,
                    "报工记录还没有准备好，或和排产任务对不上，系统无法用这些记录确认排产约束。请刷新重试；仍不行请联系维护人员。",
                    details=details)


def ledger_read_snapshot(conn):
    """排产读台账的只读快照，当前正式计划经 ``current_execution_plan`` 取。打开时不读任何东西，事实在读事务里首次用到
    时才读（``ExecutionLedgerReader.read_snapshot``）。"""
    return ExecutionLedgerReader(conn, current_plan_provider=current_execution_plan).read_snapshot()
