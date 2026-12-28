"""Explicit run-ledger schema and contract validation."""

from core.models.enums import (
    RETENTION_REASON_VALUES,
    RUN_CANDIDATE_STRATEGY_ROLE_VALUES,
    RUN_RESULT_STATE_VALUES,
    SOURCE_TYPE_VALUES,
    enum_check,
    nullable_enum_check,
    time_us_check,
)

RUN_TABLES = (
    "WorkbenchRunJobs",
    "WorkbenchRunReceipts",
    "WorkbenchRunCandidates",
    "WorkbenchRunCandidateTasks",
)
_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"
_ISO_US_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]"
)


def _iso_us_predicate(col: str) -> str:
    return (
        f"typeof({col})='text' AND length({col})=26 AND {col} GLOB '{_ISO_US_GLOB}'"
        f" AND {col}>='0001-01-01T00:00:00.000000'"
        f" AND strftime('%Y-%m-%dT%H:%M:%S', substr({col},1,19), '+0 seconds') IS substr({col},1,19)"
    )


def workbench_run_objects():
    objects = {
        "WorkbenchRunJobs": """CREATE TABLE WorkbenchRunJobs (
            run_ref {} PRIMARY KEY,
            run_seq INTEGER NOT NULL UNIQUE CHECK(typeof(run_seq)='integer' AND run_seq>=1),
            request_key TEXT NOT NULL UNIQUE,
            input_ref TEXT NOT NULL, normalized_input_json TEXT NOT NULL,
            conditions_archive_json TEXT NOT NULL,
            execution_json TEXT NOT NULL, dispositions_json TEXT NOT NULL,
            accepted_at TEXT NOT NULL CHECK({accepted_at}),
            state TEXT NOT NULL {state},
            started_at TEXT NOT NULL CHECK({started_at}),
            finished_at TEXT NOT NULL CHECK({finished_at}),
            selected_candidate_ref TEXT NOT NULL CHECK(length(selected_candidate_ref)=48 AND selected_candidate_ref NOT GLOB '*[^0-9a-f]*'),
            baseline_plan_ref TEXT CHECK(baseline_plan_ref IS NULL OR (length(baseline_plan_ref)=48 AND baseline_plan_ref NOT GLOB '*[^0-9a-f]*')),
            baseline_version INTEGER CHECK(baseline_version IS NULL OR (typeof(baseline_version)='integer' AND baseline_version>=1))
        )""".format(
            _REF.format("run_ref"),
            accepted_at=_iso_us_predicate("accepted_at"),
            started_at=_iso_us_predicate("started_at"),
            finished_at=_iso_us_predicate("finished_at"),
            state=enum_check("state", RUN_RESULT_STATE_VALUES),
        ),
        "WorkbenchRunReceipts": """CREATE TABLE WorkbenchRunReceipts (
            receipt_ref {} PRIMARY KEY, run_ref TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL {state},
            result_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref)
        )""".format(_REF.format("receipt_ref"), state=enum_check("state", RUN_RESULT_STATE_VALUES)),
        "WorkbenchRunCandidates": """CREATE TABLE WorkbenchRunCandidates (
            candidate_ref {} PRIMARY KEY, run_ref TEXT NOT NULL, candidate_key TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>=0),
            task_count INTEGER NOT NULL CHECK(typeof(task_count)='integer' AND task_count>=0),
            artifact_json TEXT NOT NULL, strategy_role TEXT {strategy_role},
            UNIQUE(run_ref,candidate_key), UNIQUE(run_ref,sequence),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref)
        )""".format(
            _REF.format("candidate_ref"),
            strategy_role=nullable_enum_check("strategy_role", RUN_CANDIDATE_STRATEGY_ROLE_VALUES),
        ),
        "WorkbenchRunCandidateTasks": """CREATE TABLE WorkbenchRunCandidateTasks (
            row_ref {} PRIMARY KEY,
            candidate_ref TEXT NOT NULL,
            operation_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            op_id INTEGER NOT NULL,
            source TEXT NOT NULL {source},
            machine_id TEXT,
            operator_id TEXT,
            start_us INTEGER NOT NULL {start_us},
            end_us INTEGER NOT NULL {end_us},
            retention_reason TEXT NOT NULL {retention_reason},
            CHECK(start_us <= end_us),
            UNIQUE(candidate_ref, ordinal),
            UNIQUE(candidate_ref, operation_ref),
            FOREIGN KEY(candidate_ref) REFERENCES WorkbenchRunCandidates(candidate_ref),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref)
        )""".format(
            _REF.format("row_ref"),
            source=enum_check("source", SOURCE_TYPE_VALUES),
            start_us=time_us_check("start_us"),
            end_us=time_us_check("end_us"),
            retention_reason=enum_check("retention_reason", RETENTION_REASON_VALUES),
        ),
        "idx_wb_run_result_time": (
            "CREATE INDEX idx_wb_run_result_time ON WorkbenchRunJobs("
            "accepted_at DESC,run_ref DESC,state,run_seq,started_at,finished_at,"
            "selected_candidate_ref,baseline_version,baseline_plan_ref)"
        ),
        "idx_wb_run_result_seq": (
            "CREATE INDEX idx_wb_run_result_seq ON WorkbenchRunJobs("
            "run_seq DESC,run_ref,accepted_at,state,started_at,finished_at,"
            "selected_candidate_ref,baseline_version,baseline_plan_ref)"
        ),
        "idx_wb_run_state_time": (
            "CREATE INDEX idx_wb_run_state_time ON WorkbenchRunJobs(state,accepted_at DESC,run_ref DESC,run_seq)"
        ),
        "idx_wb_run_started": "CREATE INDEX idx_wb_run_started ON WorkbenchRunJobs(started_at,run_ref)",
        "idx_wb_run_finished": "CREATE INDEX idx_wb_run_finished ON WorkbenchRunJobs(finished_at,run_ref)",
    }
    for table in RUN_TABLES:
        stem = table[len("Workbench") :].lower()
        for event in ("UPDATE", "DELETE"):
            name = "wb_" + stem + "_no_" + event.lower()
            objects[name] = (
                f"CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END"
            )
    return objects
