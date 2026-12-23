"""Indexes for exact run-time ordering and operation foreign-key lookups."""


def run_history_sort_expressions(field):
    """Keep the query and its index on the same seconds/fraction representation."""
    return "substr(" + field + ",1,19)", "substr(" + field + " || '0000000',21,6)"


ADDED = {
    **{
        "idx_wb_run_" + stem + "_sort": "CREATE INDEX idx_wb_run_"
        + stem
        + "_sort ON WorkbenchRunJobs("
        + ",".join(run_history_sort_expressions(stem + "_at"))
        + ",run_ref)"
        for stem in ("accepted", "started", "finished")
    },
    "idx_material_stage_operation": "CREATE INDEX idx_material_stage_operation ON BatchMaterialStages(operation_id)",
}


def objects():
    return ADDED
