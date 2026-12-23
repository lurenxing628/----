"""Explicit trial schema and contract validation."""

from core.models.enums import TRIAL_BASE_KIND_VALUES, TRIAL_DRAFT_STATUS_VALUES, TrialDraftStatus, enum_check

TRIAL_TABLES = (
    "WorkbenchTrialDrafts",
    "WorkbenchTrialRows",
    "WorkbenchTrialChanges",
    "WorkbenchTrialScenarios",
    "WorkbenchTrialScenarioRows",
)
_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"


def workbench_trial_objects():
    objects = {
        "WorkbenchTrialDrafts": """CREATE TABLE WorkbenchTrialDrafts (
            draft_ref {} PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '' CHECK(typeof(name)='text' AND length(name)<=120 AND instr(name, char(0))=0),
            base_kind TEXT NOT NULL {base_kind},
            base_ref {}, admission_json TEXT NOT NULL,
            row_count INTEGER NOT NULL CHECK(typeof(row_count)='integer' AND row_count>0),
            revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=1),
            status TEXT NOT NULL {status},
            validation_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            local_operator TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""".format(
            _REF.format("draft_ref"),
            _REF.format("base_ref"),
            base_kind=enum_check("base_kind", TRIAL_BASE_KIND_VALUES),
            status=enum_check("status", TRIAL_DRAFT_STATUS_VALUES),
        ),
        "WorkbenchTrialRows": """CREATE TABLE WorkbenchTrialRows (
            row_ref {} PRIMARY KEY, task_ref {} UNIQUE, draft_ref TEXT NOT NULL,
            operation_ref TEXT NOT NULL, source_task_ref TEXT, source_row_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            original_json TEXT NOT NULL, current_json TEXT NOT NULL,
            UNIQUE(draft_ref,operation_ref), UNIQUE(draft_ref,ordinal),
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref)
        )""".format(_REF.format("row_ref"), _REF.format("task_ref")),
        "WorkbenchTrialChanges": """CREATE TABLE WorkbenchTrialChanges (
            change_ref {} PRIMARY KEY, draft_ref TEXT NOT NULL, task_ref TEXT NOT NULL,
            revision INTEGER NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
            validation_json TEXT NOT NULL, recorded_at TEXT NOT NULL, local_operator TEXT NOT NULL,
            request_key TEXT NOT NULL UNIQUE, UNIQUE(draft_ref,revision),
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(task_ref) REFERENCES WorkbenchTrialRows(task_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""".format(_REF.format("change_ref")),
        "WorkbenchTrialScenarios": """CREATE TABLE WorkbenchTrialScenarios (
            scenario_ref {} PRIMARY KEY, draft_ref TEXT NOT NULL, name TEXT NOT NULL,
            revision INTEGER NOT NULL, snapshot_json TEXT NOT NULL, resources_json TEXT NOT NULL,
            saved_at TEXT NOT NULL, local_operator TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            FOREIGN KEY(draft_ref) REFERENCES WorkbenchTrialDrafts(draft_ref),
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""".format(_REF.format("scenario_ref")),
        "WorkbenchTrialScenarioRows": """CREATE TABLE WorkbenchTrialScenarioRows (
            row_ref {} PRIMARY KEY, task_ref {} UNIQUE, scenario_ref TEXT NOT NULL,
            source_row_ref TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
            operation_ref TEXT NOT NULL,
            current_json TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE(scenario_ref,source_row_ref), UNIQUE(scenario_ref,ordinal),
            FOREIGN KEY(scenario_ref) REFERENCES WorkbenchTrialScenarios(scenario_ref),
            FOREIGN KEY(source_row_ref) REFERENCES WorkbenchTrialRows(row_ref)
        )""".format(_REF.format("row_ref"), _REF.format("task_ref")),
        # 试调目录的分页子查询（草稿默认、按状态、按来源，方案默认）各按一条与目录顺序同向的索引取当页，不做临时排序；
        # 草稿页的方案计数/最近保存时间、方案按草稿筛选走 idx_wb_trial_scenario_draft；方案按来源先经来源索引找到草稿。
        "idx_wb_trial_updated": "CREATE INDEX idx_wb_trial_updated ON WorkbenchTrialDrafts(updated_at DESC,draft_ref ASC)",
        "idx_wb_trial_status": "CREATE INDEX idx_wb_trial_status ON WorkbenchTrialDrafts(status,updated_at DESC,draft_ref ASC)",
        "idx_wb_trial_base": (
            "CREATE INDEX idx_wb_trial_base ON WorkbenchTrialDrafts(base_kind,base_ref,updated_at DESC,draft_ref ASC)"
        ),
        "idx_wb_trial_scenario_saved": (
            "CREATE INDEX idx_wb_trial_scenario_saved ON WorkbenchTrialScenarios(saved_at DESC,scenario_ref ASC)"
        ),
        "idx_wb_trial_scenario_draft": (
            "CREATE INDEX idx_wb_trial_scenario_draft ON WorkbenchTrialScenarios(draft_ref,saved_at DESC)"
        ),
    }
    for table in TRIAL_TABLES:
        events = ("DELETE",) if table in TRIAL_TABLES[:2] else ("UPDATE", "DELETE")
        for event in events:
            name = "wb_" + table[9:].lower() + "_no_" + event.lower()
            objects[name] = (
                f"CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT,'trial evidence is permanent'); END"
            )
    for table, keys in (
        (
            TRIAL_TABLES[0],
            (
                "draft_ref",
                "name",
                "base_kind",
                "base_ref",
                "admission_json",
                "row_count",
                "created_at",
                "local_operator",
                "request_key",
            ),
        ),
        (
            TRIAL_TABLES[1],
            (
                "row_ref",
                "task_ref",
                "draft_ref",
                "operation_ref",
                "source_task_ref",
                "source_row_ref",
                "ordinal",
                "original_json",
            ),
        ),
    ):
        name = "wb_" + table[9:].lower() + "_identity"
        objects[name] = (
            "CREATE TRIGGER {} BEFORE UPDATE OF {} ON {} WHEN {} BEGIN SELECT RAISE(ABORT,'trial baseline is immutable'); END".format(
                name, ", ".join(keys), table, " OR ".join(f"NEW.{key} IS NOT OLD.{key}" for key in keys)
            )
        )
    objects["wb_trial_transition"] = f"""CREATE TRIGGER wb_trial_transition BEFORE UPDATE ON WorkbenchTrialDrafts
        WHEN OLD.status<>'{TrialDraftStatus.EDITING.value}' OR NEW.revision<>OLD.revision+1
        BEGIN SELECT RAISE(ABORT,'invalid trial transition'); END"""
    objects["wb_trial_closed_rows"] = f"""CREATE TRIGGER wb_trial_closed_rows BEFORE UPDATE ON WorkbenchTrialRows
        WHEN (SELECT status FROM WorkbenchTrialDrafts WHERE draft_ref=OLD.draft_ref)<>'{TrialDraftStatus.EDITING.value}'
        BEGIN SELECT RAISE(ABORT,'closed trial is immutable'); END"""
    return objects
