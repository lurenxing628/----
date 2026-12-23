"""Frozen external scheduling context belongs to the batch operation, not its template."""

from core.models.enums import (
    BATCH_EXTERNAL_CONTEXT_ORIGIN_VALUES,
    MERGE_MODE_VALUES,
    enum_check,
    nullable_enum_check,
    nullable_external_cycle_us_check,
    nullable_positive_count_check,
    positive_count_check,
)


def objects():
    return {
        "BatchExternalContexts": f"""CREATE TABLE BatchExternalContexts (
            operation_id INTEGER PRIMARY KEY,
            part_no TEXT NOT NULL, sequence INTEGER NOT NULL {positive_count_check("sequence")},
            template_operation_id INTEGER, template_status TEXT,
            group_id TEXT,
            start_sequence INTEGER {nullable_positive_count_check("start_sequence")},
            end_sequence INTEGER {nullable_positive_count_check("end_sequence")},
            merge_mode TEXT {nullable_enum_check("merge_mode", MERGE_MODE_VALUES)},
            total_us INTEGER {nullable_external_cycle_us_check("total_us")}, supplier_id TEXT, group_ref TEXT,
            template_operation_ref TEXT,
            origin TEXT NOT NULL {enum_check("origin", BATCH_EXTERNAL_CONTEXT_ORIGIN_VALUES)},
            captured_at TEXT NOT NULL,
            CHECK ((start_sequence IS NULL) = (end_sequence IS NULL) AND (start_sequence IS NULL OR start_sequence <= end_sequence)),
            FOREIGN KEY(operation_id) REFERENCES BatchOperations(id) ON DELETE CASCADE)""",
    }
