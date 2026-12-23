"""在制工序的现场进度登记：暂停让机记录与人工确认的预计完工时刻。

暂停记录是现场证据，不能删除、身份列不可改；关闭时刻与关闭方式可受控更新（撤销误报的复工报工时同事务恢复为
未关闭）。预计完工随暂停或完工在同一事务里删除。两张表都属执行台账来源。
"""

from __future__ import annotations

from typing import Dict

from core.models.enums import EXECUTION_PAUSE_CLOSED_KIND_VALUES, nonblank_text_check, nullable_enum_check

_REF = "TEXT NOT NULL CHECK(length({0}) = 48 AND {0} NOT GLOB '*[^0-9a-f]*')"
_PAUSE_IDENTITY = (
    "pause_ref",
    "operation_ref",
    "paused_at",
    "reason",
    "local_operator",
    "declared_operator",
    "request_key",
)


def execution_progress_objects() -> Dict[str, str]:
    return {
        "OperationExecutionPauses": f"""CREATE TABLE OperationExecutionPauses (
            pause_ref {_REF.format("pause_ref")} PRIMARY KEY,
            operation_ref TEXT NOT NULL,
            paused_at TEXT NOT NULL,
            reason TEXT NOT NULL {nonblank_text_check("reason")},
            local_operator TEXT NOT NULL {nonblank_text_check("local_operator")},
            declared_operator TEXT NOT NULL {nonblank_text_check("declared_operator")},
            closed_at TEXT,
            closed_kind TEXT {nullable_enum_check("closed_kind", EXECUTION_PAUSE_CLOSED_KIND_VALUES)},
            request_key TEXT NOT NULL UNIQUE,
            CHECK((closed_kind IS NULL) = (closed_at IS NULL)),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""",
        "idx_op_exec_pauses_open": (
            "CREATE UNIQUE INDEX idx_op_exec_pauses_open ON OperationExecutionPauses(operation_ref) "
            "WHERE closed_kind IS NULL"
        ),
        "wb_op_exec_pauses_identity_immutable": (
            "CREATE TRIGGER wb_op_exec_pauses_identity_immutable BEFORE UPDATE ON OperationExecutionPauses WHEN "
            + " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in _PAUSE_IDENTITY)
            + " BEGIN SELECT RAISE(ABORT, 'execution pause identity is immutable'); END"
        ),
        "wb_op_exec_pauses_no_delete": (
            "CREATE TRIGGER wb_op_exec_pauses_no_delete BEFORE DELETE ON OperationExecutionPauses "
            "BEGIN SELECT RAISE(ABORT, 'execution pause is permanent'); END"
        ),
        "OperationFinishEstimates": f"""CREATE TABLE OperationFinishEstimates (
            operation_ref TEXT PRIMARY KEY NOT NULL,
            estimated_finish_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            local_operator TEXT NOT NULL {nonblank_text_check("local_operator")},
            declared_operator TEXT NOT NULL {nonblank_text_check("declared_operator")},
            request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""",
    }
