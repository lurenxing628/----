"""Projections of the original run archive: permanent once written; a run's decision row is completed once at its end."""

from core.models.enums import (
    RUN_RESOURCE_VIEW_VALUES,
    SOURCE_TYPE_VALUES,
    enum_check,
    flag_check,
    nullable_enum_check,
    nullable_time_us_check,
    positive_count_check,
)

READ_MODEL_TABLES = (
    "WorkbenchRunDecisionReadModels",
    "WorkbenchRunCandidateReadModels",
    "WorkbenchRunSideBatches",
    "WorkbenchRunOperationCatalog",
    "WorkbenchRunSideOperations",
    "WorkbenchRunSideResources",
    "WorkbenchRunSideResourceDays",
    "WorkbenchRunCatalogMachines",
)
_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"


def objects():
    definitions = {
        "WorkbenchRunDecisionReadModels": """CREATE TABLE WorkbenchRunDecisionReadModels (
            run_ref {} PRIMARY KEY,
            scope_json TEXT NOT NULL, header_json TEXT,
            context_json TEXT NOT NULL, memberships_json TEXT NOT NULL,
            calendar_json TEXT NOT NULL, official_json TEXT NOT NULL,
            official_arrangements_json TEXT NOT NULL, process_json TEXT,
            CHECK((header_json IS NULL AND process_json IS NULL) OR header_json IS NOT NULL),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(_REF.format("run_ref")),
        "WorkbenchRunCandidateReadModels": """CREATE TABLE WorkbenchRunCandidateReadModels (
            candidate_ref {} PRIMARY KEY, run_ref TEXT NOT NULL,
            summary_json TEXT NOT NULL, preparation_json TEXT NOT NULL,
            completion_json TEXT NOT NULL, arrangements_json TEXT NOT NULL,
            FOREIGN KEY(candidate_ref) REFERENCES WorkbenchRunCandidates(candidate_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(_REF.format("candidate_ref")),
        "WorkbenchRunSideBatches": """CREATE TABLE WorkbenchRunSideBatches (
            run_ref {},
            side_key TEXT NOT NULL,
            batch_ref TEXT NOT NULL,
            batch_label TEXT,
            is_overdue INTEGER,
            delay_hours REAL,
            finish_us INTEGER {finish_us},
            status TEXT NOT NULL,
            deferred_count INTEGER NOT NULL,
            unplanned_count INTEGER NOT NULL,
            detail_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, batch_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref"), finish_us=nullable_time_us_check("finish_us")),
        "WorkbenchRunOperationCatalog": """CREATE TABLE WorkbenchRunOperationCatalog (
            run_ref {},
            operation_ref TEXT NOT NULL,
            batch_ref TEXT,
            batch_label TEXT,
            sequence INTEGER NOT NULL {sequence},
            saved_machine_ref TEXT,
            label_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, operation_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref"), sequence=positive_count_check("sequence")),
        "WorkbenchRunSideOperations": """CREATE TABLE WorkbenchRunSideOperations (
            run_ref {},
            side_key TEXT NOT NULL,
            operation_ref TEXT NOT NULL,
            arranged INTEGER NOT NULL {arranged},
            deferred INTEGER NOT NULL {deferred},
            allocation_state TEXT NOT NULL,
            is_remaining INTEGER NOT NULL {is_remaining},
            start_us INTEGER {start_us},
            end_us INTEGER {end_us},
            machine_identity TEXT,
            operator_identity TEXT,
            supplier_identity TEXT,
            source TEXT {source},
            resource_refs_json TEXT NOT NULL,
            setup_hours REAL,
            required_hours REAL,
            arrangement_json TEXT,
            preparation_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, operation_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref"), start_us=nullable_time_us_check("start_us"), end_us=nullable_time_us_check("end_us"),
                arranged=flag_check("arranged"), deferred=flag_check("deferred"), is_remaining=flag_check("is_remaining"),
                source=nullable_enum_check("source", SOURCE_TYPE_VALUES)),
        "WorkbenchRunSideResources": """CREATE TABLE WorkbenchRunSideResources (
            run_ref {},
            side_key TEXT NOT NULL,
            resource_view TEXT NOT NULL {resource_view},
            window_rows_json TEXT NOT NULL,
            day_filter_summaries_json TEXT NOT NULL,
            drill_bounds_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, resource_view),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref"), resource_view=enum_check("resource_view", RUN_RESOURCE_VIEW_VALUES)),
        "WorkbenchRunSideResourceDays": """CREATE TABLE WorkbenchRunSideResourceDays (
            run_ref {},
            side_key TEXT NOT NULL,
            resource_view TEXT NOT NULL {resource_view},
            resource_ref TEXT NOT NULL,
            group_key TEXT NOT NULL,
            period_json TEXT NOT NULL,
            PRIMARY KEY(run_ref, side_key, resource_view, resource_ref, group_key),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref"), resource_view=enum_check("resource_view", RUN_RESOURCE_VIEW_VALUES)),
        "WorkbenchRunCatalogMachines": """CREATE TABLE WorkbenchRunCatalogMachines (
            run_ref {},
            machine_ref TEXT NOT NULL,
            label TEXT,
            PRIMARY KEY(run_ref, machine_ref),
            FOREIGN KEY(run_ref) REFERENCES WorkbenchRunJobs(run_ref))""".format(
                _REF.format("run_ref")),
        "idx_wb_run_input": "CREATE INDEX idx_wb_run_input ON WorkbenchRunJobs(input_ref)",
        "idx_wb_run_candidate_model_run": "CREATE INDEX idx_wb_run_candidate_model_run "
            "ON WorkbenchRunCandidateReadModels(run_ref,candidate_ref)",
        "idx_wb_run_accepted": "CREATE INDEX idx_wb_run_accepted ON WorkbenchRunJobs(accepted_at,run_ref)",
        "idx_wb_run_op_cat_batch": "CREATE INDEX idx_wb_run_op_cat_batch "
            "ON WorkbenchRunOperationCatalog(run_ref, batch_ref)",
        "idx_wb_run_side_ops_alloc": "CREATE INDEX idx_wb_run_side_ops_alloc "
            "ON WorkbenchRunSideOperations(run_ref, side_key, allocation_state)",
    }
    for table in READ_MODEL_TABLES:
        stem = table[len("Workbench"):].lower()
        # 决策读模型受理时写入，终态时只补写一次运行结论，其余读模型写入后不再改。
        for event in ("DELETE",) if table == "WorkbenchRunDecisionReadModels" else ("UPDATE", "DELETE"):
            name = "wb_" + stem + "_no_" + event.lower()
            definitions[name] = "CREATE TRIGGER " + name + " BEFORE " + event + " ON " + table + \
                " BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END"
    admitted = ("run_ref", "scope_json", "calendar_json", "official_arrangements_json")
    definitions["wb_rundecisionreadmodels_finish_once"] = """CREATE TRIGGER wb_rundecisionreadmodels_finish_once
        BEFORE UPDATE ON WorkbenchRunDecisionReadModels WHEN OLD.header_json IS NOT NULL OR NEW.header_json IS NULL OR {}
        BEGIN SELECT RAISE(ABORT,'run read model is permanent'); END""".format(
            " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in admitted))
    return definitions
