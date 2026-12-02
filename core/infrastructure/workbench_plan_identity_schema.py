"""Permanent operation instance refs, maintained on BatchOperations writes.

Operation refs retain tombstones on delete so historical ledger and schedule
records keep their permanent identity. Official plan and task refs are persisted
directly on ScheduleHistory(plan_ref) and Schedule(task_ref).
"""

from __future__ import annotations

from typing import Dict

from core.models.enums import flag_check

from .workbench_metadata_schema import entity_key_sql

_REF = "TEXT PRIMARY KEY NOT NULL CHECK(length(ref) = 48 AND ref NOT GLOB '*[^0-9a-f]*')"
_RANDOM = "lower(hex(randomblob(24)))"
_NEW_KEY = entity_key_sql(("id",), "NEW")
_OLD_KEY = entity_key_sql(("id",), "OLD")


def plan_identity_objects() -> Dict[str, str]:
    return {
        "WorkbenchPlanSourceRefs": f"""CREATE TABLE WorkbenchPlanSourceRefs (
        ref {_REF},
        source_key TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1 {flag_check('active')}
    )""",
        "idx_wb_plan_source_key": (
            "CREATE UNIQUE INDEX idx_wb_plan_source_key "
            "ON WorkbenchPlanSourceRefs(source_key) WHERE active = 1"
        ),
        "wb_plan_operation_insert": (
            'CREATE TRIGGER wb_plan_operation_insert AFTER INSERT ON "BatchOperations" BEGIN '
            f"INSERT INTO WorkbenchPlanSourceRefs(ref, source_key) VALUES ({_RANDOM}, {_NEW_KEY}); END"
        ),
        "wb_plan_operation_delete": (
            'CREATE TRIGGER wb_plan_operation_delete AFTER DELETE ON "BatchOperations" BEGIN '
            f"UPDATE WorkbenchPlanSourceRefs SET active = 0 WHERE active = 1 AND source_key = {_OLD_KEY}; END"
        ),
    }
