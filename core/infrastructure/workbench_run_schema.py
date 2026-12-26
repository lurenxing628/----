"""Explicit run-ledger schema and contract validation."""

from core.models.enums import (
    RETENTION_REASON_VALUES,
    RUN_CANDIDATE_STRATEGY_ROLE_VALUES,
    RUN_STATE_VALUES,
    RUN_TERMINAL_STATE_VALUES,
    SOURCE_TYPE_VALUES,
    RunState,
    enum_check,
    enum_predicate,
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
            run_ref {} PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
            input_ref TEXT NOT NULL, normalized_input_json TEXT NOT NULL,
            revisions_json TEXT NOT NULL, conditions_archive_json TEXT NOT NULL,
            execution_json TEXT NOT NULL, dispositions_json TEXT NOT NULL,
            accepted_at TEXT NOT NULL CHECK({accepted_at}),
            state TEXT NOT NULL {state},
            executor_ref TEXT,
            started_at TEXT CHECK(started_at IS NULL OR ({started_at})),
            finished_at TEXT CHECK(finished_at IS NULL OR ({finished_at})),
            error_json TEXT,
            CHECK((state='{queued}' AND executor_ref IS NULL
                   AND started_at IS NULL AND finished_at IS NULL)
               OR (state='{running}' AND executor_ref IS NOT NULL
                   AND started_at IS NOT NULL AND finished_at IS NULL)
               OR ({terminal} AND finished_at IS NOT NULL))
        )""".format(
            _REF.format("run_ref"),
            accepted_at=_iso_us_predicate("accepted_at"),
            started_at=_iso_us_predicate("started_at"),
            finished_at=_iso_us_predicate("finished_at"),
            state=enum_check("state", RUN_STATE_VALUES),
            queued=RunState.QUEUED.value,
            running=RunState.RUNNING.value,
            terminal=enum_predicate("state", RUN_TERMINAL_STATE_VALUES),
        ),
        "WorkbenchRunReceipts": """CREATE TABLE WorkbenchRunReceipts (
            receipt_ref {} PRIMARY KEY, run_ref TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL {state},
            result_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref)
        )""".format(_REF.format("receipt_ref"), state=enum_check("state", RUN_TERMINAL_STATE_VALUES)),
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
        "idx_wb_run_state": "CREATE INDEX idx_wb_run_state ON WorkbenchRunJobs(state,accepted_at,run_ref)",
        "idx_wb_run_started": "CREATE INDEX idx_wb_run_started ON WorkbenchRunJobs(started_at,run_ref)",
        "idx_wb_run_finished": "CREATE INDEX idx_wb_run_finished ON WorkbenchRunJobs(finished_at,run_ref)",
    }
    for table in RUN_TABLES:
        stem = table[len("Workbench") :].lower()
        for event in ("DELETE",) if table == "WorkbenchRunJobs" else ("UPDATE", "DELETE"):
            name = "wb_" + stem + "_no_" + event.lower()
            objects[name] = (
                f"CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT,'run ledger is permanent'); END"
            )
    immutable = (
        "run_ref",
        "request_key",
        "input_ref",
        "normalized_input_json",
        "revisions_json",
        "conditions_archive_json",
        "execution_json",
        "dispositions_json",
        "accepted_at",
    )
    objects["wb_run_admission_immutable"] = """CREATE TRIGGER wb_run_admission_immutable
        BEFORE UPDATE OF {} ON WorkbenchRunJobs WHEN {}
        BEGIN SELECT RAISE(ABORT,'run admission is immutable'); END""".format(
        ", ".join(immutable),
        " OR ".join(f"NEW.{key} IS NOT OLD.{key}" for key in immutable),
    )
    objects["wb_run_state_transition"] = f"""CREATE TRIGGER wb_run_state_transition
        BEFORE UPDATE ON WorkbenchRunJobs WHEN
        {enum_predicate("OLD.state", RUN_TERMINAL_STATE_VALUES)} OR
        NOT (NEW.state=OLD.state
             OR (OLD.state='{RunState.QUEUED.value}' AND {enum_predicate("NEW.state", (RunState.RUNNING.value, RunState.INTERRUPTED.value))})
             OR (OLD.state='{RunState.RUNNING.value}' AND {enum_predicate("NEW.state", RUN_TERMINAL_STATE_VALUES)}))
        BEGIN SELECT RAISE(ABORT,'invalid run transition'); END"""
    return objects
