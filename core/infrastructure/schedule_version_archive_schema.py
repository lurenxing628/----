"""已发布正式版本的自有归档：版本批次头、待料工序、冻结历史报工分段、冻结工艺前驱、关键链与显式撤出。

回看任一版本只读这一版的 ``Schedule`` 行与这里的版本表（``ScheduleVersionBatches``、
``ScheduleDeferredOperations``、``ScheduleFrozenSegments``、``ScheduleVersionRelations``、
``ScheduleCriticalChain``），不再反查活表 ``Batches`` / ``BatchOperations``；当前在用底盘再扣除
``ScheduleBatchWithdrawals`` 登记撤出的批次。批次头、待料工序、冻结分段、冻结工艺前驱与关键链随
``ScheduleHistory`` 头行同事务写入，排程行、待料工序与撤出登记都按 ``(version, 批次)`` 复合外键引用这一版的批次头，
冻结历史报工分段按 ``(version, operation_ref)`` 复合外键引用这一版的排程行。待料工序与排程行冻结同一套工序快照列
（工序编码、工种、来源、工时标准微秒、目标与批次数量、供应商，值域约束同 ``Schedule``），另记本道外协周期微秒
``ext_us``（约束同 ``BatchOperations``）；它没有排上，所以没有剩余数量、设备与人员。
"""

from __future__ import annotations

from typing import Dict

from core.models.enums import (
    BATCH_PRIORITY_VALUES,
    DEFERRED_OPERATION_REASON_VALUES,
    SCHEDULE_QUANTITY_BASIS_VALUES,
    SOURCE_TYPE_VALUES,
    business_code_check,
    count_check,
    enum_check,
    nonblank_text_check,
    nullable_business_code_check,
    nullable_demand_us_check,
    nullable_external_cycle_us_check,
    nullable_nonblank_text_check,
    positive_count_check,
    time_us_check,
)


def schedule_version_archive_objects() -> Dict[str, str]:
    return {
        "ScheduleVersionBatches": f"""CREATE TABLE ScheduleVersionBatches (
    version     INTEGER NOT NULL,
    batch_ref   TEXT NOT NULL,
    batch_id    TEXT NOT NULL {business_code_check("batch_id")},
    plan_code   TEXT {nullable_nonblank_text_check("plan_code")},
    part_no     TEXT NOT NULL {business_code_check("part_no")},
    part_name   TEXT,
    quantity    INTEGER NOT NULL {positive_count_check("quantity")},
    due_date    DATE,
    priority    TEXT NOT NULL {enum_check("priority", BATCH_PRIORITY_VALUES)},
    PRIMARY KEY (version, batch_ref),
    UNIQUE (version, batch_id),
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version),
    FOREIGN KEY (batch_ref) REFERENCES WorkbenchEntityRefs(ref)
)""",
        "ScheduleDeferredOperations": f"""CREATE TABLE ScheduleDeferredOperations (
    version         INTEGER NOT NULL,
    operation_ref   TEXT NOT NULL,
    op_code         TEXT NOT NULL {business_code_check("op_code")},
    batch_ref       TEXT NOT NULL,
    batch_id        TEXT NOT NULL,
    seq             INTEGER NOT NULL {positive_count_check("seq")},
    piece_id        TEXT {nullable_business_code_check("piece_id")},
    op_type_name    TEXT NOT NULL,
    op_type_ref     TEXT,
    op_type_label   TEXT,
    source          TEXT NOT NULL {enum_check("source", SOURCE_TYPE_VALUES)},
    setup_us        INTEGER {nullable_demand_us_check("setup_us")},
    unit_us         INTEGER {nullable_demand_us_check("unit_us")},
    ext_us          INTEGER {nullable_external_cycle_us_check("ext_us")},
    quantity        INTEGER,
    batch_quantity  INTEGER,
    quantity_basis  TEXT NOT NULL {enum_check("quantity_basis", SCHEDULE_QUANTITY_BASIS_VALUES)},
    quantity_reason TEXT,
    supplier_id     TEXT,
    supplier_ref    TEXT,
    supplier_label  TEXT,
    reason          TEXT NOT NULL {enum_check("reason", DEFERRED_OPERATION_REASON_VALUES)},
    CHECK ((source = 'internal' AND setup_us IS NOT NULL AND unit_us IS NOT NULL) OR source = 'external'),
    PRIMARY KEY (version, operation_ref),
    FOREIGN KEY (operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
    FOREIGN KEY (version, batch_ref) REFERENCES ScheduleVersionBatches(version, batch_ref)
)""",
        "idx_schedule_deferred_version_batch": (
            "CREATE INDEX idx_schedule_deferred_version_batch ON ScheduleDeferredOperations(version, batch_ref)"
        ),
        "ScheduleBatchWithdrawals": f"""CREATE TABLE ScheduleBatchWithdrawals (
    version             INTEGER NOT NULL,
    batch_ref           TEXT NOT NULL,
    batch_id            TEXT NOT NULL,
    withdrawn_at        TEXT NOT NULL,
    local_operator      TEXT NOT NULL {nonblank_text_check("local_operator")},
    declared_operator   TEXT NOT NULL {nonblank_text_check("declared_operator")},
    reason              TEXT NOT NULL {nonblank_text_check("reason")},
    request_key         TEXT NOT NULL UNIQUE,
    PRIMARY KEY (version, batch_ref),
    FOREIGN KEY (version, batch_ref) REFERENCES ScheduleVersionBatches(version, batch_ref),
    FOREIGN KEY (request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
)""",
        "wb_schedule_withdrawals_no_update": (
            "CREATE TRIGGER wb_schedule_withdrawals_no_update BEFORE UPDATE ON ScheduleBatchWithdrawals "
            "BEGIN SELECT RAISE(ABORT, 'schedule withdrawals are permanent'); END"
        ),
        "wb_schedule_withdrawals_no_delete": (
            "CREATE TRIGGER wb_schedule_withdrawals_no_delete BEFORE DELETE ON ScheduleBatchWithdrawals "
            "BEGIN SELECT RAISE(ABORT, 'schedule withdrawals are permanent'); END"
        ),
        "ScheduleFrozenSegments": f"""CREATE TABLE ScheduleFrozenSegments (
    version        INTEGER NOT NULL,
    operation_ref  TEXT NOT NULL,
    segment_index  INTEGER NOT NULL {count_check("segment_index")},
    start_us       INTEGER NOT NULL {time_us_check("start_us")},
    end_us         INTEGER NOT NULL {time_us_check("end_us")},
    machine_ref    TEXT NOT NULL CHECK(length(machine_ref) = 48 AND machine_ref NOT GLOB '*[^0-9a-f]*'),
    machine_label  TEXT NOT NULL,
    operator_ref   TEXT NOT NULL CHECK(length(operator_ref) = 48 AND operator_ref NOT GLOB '*[^0-9a-f]*'),
    operator_label TEXT NOT NULL,
    report_ref     TEXT NOT NULL CHECK(length(report_ref) = 48 AND report_ref NOT GLOB '*[^0-9a-f]*'),
    CHECK (start_us < end_us),
    PRIMARY KEY (version, operation_ref, segment_index),
    FOREIGN KEY (version, operation_ref) REFERENCES Schedule(version, operation_ref)
)""",
        "idx_schedule_frozen_segments_version_span": (
            "CREATE INDEX idx_schedule_frozen_segments_version_span "
            "ON ScheduleFrozenSegments(version, end_us, start_us)"
        ),
        "ScheduleVersionRelations": """CREATE TABLE ScheduleVersionRelations (
    version                INTEGER PRIMARY KEY NOT NULL,
    predecessor_refs_json  TEXT NOT NULL,
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version)
)""",
        "ScheduleCriticalChain": """CREATE TABLE ScheduleCriticalChain (
    version                  INTEGER PRIMARY KEY NOT NULL,
    critical_task_refs_json  TEXT NOT NULL,
    critical_edges_json      TEXT NOT NULL,
    FOREIGN KEY (version) REFERENCES ScheduleHistory(version)
)""",
    }
