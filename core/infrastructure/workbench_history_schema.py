"""Explicit history catalog schema and contract validation."""

from core.models.enums import (
    ADOPTION_SOURCE_KIND_VALUES,
    RUN_TERMINAL_STATE_VALUES,
    RUN_UNFINISHED_STATE_VALUES,
    enum_predicate,
    nullable_time_us_check,
)


def _digest_check(column):
    """条件指纹可空；非空时是 32 位小写十六进制（blake2b digest_size=16）。"""
    return (
        f"CHECK({column} IS NULL OR (typeof({column}) = 'text' AND length({column}) = 32 "
        f"AND {column} NOT GLOB '*[^0-9a-f]*'))"
    )


def workbench_history_objects():
    run_unfinished = enum_predicate("state", RUN_UNFINISHED_STATE_VALUES)
    run_terminal = enum_predicate("state", RUN_TERMINAL_STATE_VALUES)
    adoption_kinds = enum_predicate("source_kind", ADOPTION_SOURCE_KIND_VALUES)
    return {
        "WorkbenchHistoryEntries": f"""CREATE TABLE WorkbenchHistoryEntries (
            entry_ref TEXT NOT NULL PRIMARY KEY,
            timeline TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            state TEXT NOT NULL,
            occurred_at TEXT,
            occurred_day TEXT,
            occurred_us INTEGER {nullable_time_us_check("occurred_us")},
            time_basis TEXT,
            static_label TEXT,
            run_ref TEXT,
            candidate_ref TEXT,
            scenario_ref TEXT,
            draft_ref TEXT,
            plan_ref TEXT,
            plan_version INTEGER,
            receipt_ref TEXT,
            request_key TEXT NOT NULL UNIQUE,
            baseline_plan_ref TEXT,
            baseline_version INTEGER,
            selected_candidate_ref TEXT,
            selection_json TEXT NOT NULL,
            times_json TEXT NOT NULL,
            objective_json TEXT NOT NULL,
            static_condition_digest TEXT {_digest_check("static_condition_digest")},
            default_7d_calendar_digest TEXT {_digest_check("default_7d_calendar_digest")},
            CHECK(
                (timeline = 'run' AND source_kind = 'run'
                 AND run_ref IS NOT NULL AND length(run_ref) = 48 AND run_ref NOT GLOB '*[^0-9a-f]*'
                 AND entry_ref = 'run:' || run_ref
                 AND (({run_unfinished} AND receipt_ref IS NULL)
                   OR ({run_terminal}
                       AND receipt_ref IS NOT NULL AND length(receipt_ref) = 48
                       AND receipt_ref NOT GLOB '*[^0-9a-f]*')))
                OR
                (timeline = 'official' AND {adoption_kinds} AND state = 'committed'
                 AND plan_version IS NOT NULL AND plan_ref IS NOT NULL
                 AND receipt_ref IS NOT NULL AND length(receipt_ref) = 32
                 AND receipt_ref NOT GLOB '*[^0-9a-f]*'
                 AND entry_ref = 'adoption:' || receipt_ref)
            ),
            FOREIGN KEY (plan_version) REFERENCES ScheduleHistory(version)
        )""",
        "idx_wb_history_timeline_order": (
            "CREATE INDEX idx_wb_history_timeline_order "
            "ON WorkbenchHistoryEntries(timeline, state, occurred_day, occurred_us, entry_ref)"
        ),
        "idx_wb_history_candidate_adoption": (
            "CREATE INDEX idx_wb_history_candidate_adoption "
            "ON WorkbenchHistoryEntries(candidate_ref) "
            "WHERE timeline = 'official' AND source_kind = 'candidate_adoption'"
        ),
        "idx_wb_history_scenario_adoption": (
            "CREATE INDEX idx_wb_history_scenario_adoption "
            "ON WorkbenchHistoryEntries(scenario_ref) "
            "WHERE timeline = 'official' AND source_kind = 'trial_adoption'"
        ),
    }
