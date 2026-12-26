"""Workbench dashboard schema and contract validation."""

from core.models.enums import (
    DASHBOARD_HANDLING_ACTION_VALUES,
    DASHBOARD_ITEM_CATEGORY_VALUES,
    DashboardItemCategory,
    enum_check,
    enum_predicate,
)

_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"
_NULLABLE_REF = "TEXT CHECK({0} IS NULL OR (length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*'))"
_RECEIPT_REF = "TEXT NOT NULL CHECK(length({0})=32 AND {0} NOT GLOB '*[^0-9a-f]*')"


def workbench_dashboard_objects():
    batch_items = enum_predicate(
        "category", (DashboardItemCategory.DELIVERY.value, DashboardItemCategory.MATERIAL.value)
    )
    task_items = enum_predicate("category", (DashboardItemCategory.ACTUAL.value, DashboardItemCategory.DOWNTIME.value))
    external = DashboardItemCategory.EXTERNAL.value
    result = {
        "WorkbenchDashboardStates": f"""CREATE TABLE WorkbenchDashboardStates (
            item_ref TEXT PRIMARY KEY NOT NULL,
            category TEXT NOT NULL {enum_check("category", DASHBOARD_ITEM_CATEGORY_VALUES)},
            batch_ref {_NULLABLE_REF.format("batch_ref")},
            task_ref {_NULLABLE_REF.format("task_ref")},
            outsourcing_ref {_NULLABLE_REF.format("outsourcing_ref")},
            revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
            handling_json TEXT NOT NULL, origin_json TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK(({batch_items} AND batch_ref IS NOT NULL AND task_ref IS NULL AND outsourcing_ref IS NULL AND item_ref = category || '-' || batch_ref)
               OR ({task_items} AND task_ref IS NOT NULL AND batch_ref IS NULL AND outsourcing_ref IS NULL AND item_ref = category || '-' || task_ref)
               OR (category='{external}' AND outsourcing_ref IS NOT NULL AND batch_ref IS NULL AND task_ref IS NULL AND item_ref = category || '-' || outsourcing_ref)),
            FOREIGN KEY(batch_ref) REFERENCES WorkbenchEntityRefs(ref),
            FOREIGN KEY(outsourcing_ref) REFERENCES WorkbenchOutsourcingReceipts(outsourcing_ref)
        )""",
        "WorkbenchDashboardHistory": f"""CREATE TABLE WorkbenchDashboardHistory (
            history_ref {_REF.format("history_ref")} PRIMARY KEY, item_ref TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>0),
            action TEXT NOT NULL {enum_check("action", DASHBOARD_HANDLING_ACTION_VALUES)},
            before_json TEXT NOT NULL, after_json TEXT NOT NULL,
            source_json TEXT NOT NULL,
            reason TEXT, local_operator TEXT NOT NULL, recorded_at TEXT NOT NULL,
            request_key TEXT NOT NULL UNIQUE,
            receipt_ref {_RECEIPT_REF.format("receipt_ref")},
            UNIQUE(item_ref,sequence), FOREIGN KEY(item_ref) REFERENCES WorkbenchDashboardStates(item_ref)
        )""",
        "wb_dashboard_state_identity": """CREATE TRIGGER wb_dashboard_state_identity BEFORE UPDATE ON WorkbenchDashboardStates
            WHEN NEW.item_ref IS NOT OLD.item_ref OR NEW.category IS NOT OLD.category
              OR NEW.batch_ref IS NOT OLD.batch_ref OR NEW.task_ref IS NOT OLD.task_ref
              OR NEW.outsourcing_ref IS NOT OLD.outsourcing_ref
              OR NEW.origin_json IS NOT OLD.origin_json OR NEW.revision<>OLD.revision+1
            BEGIN SELECT RAISE(ABORT,'dashboard origin is permanent'); END""",
    }
    for table, events in (
        ("WorkbenchDashboardHistory", ("UPDATE", "DELETE")),
        ("WorkbenchDashboardStates", ("DELETE",)),
    ):
        for event in events:
            name = "wb_dashboard_" + table[18:].lower() + "_no_" + event.lower()
            result[name] = (
                f"CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT,'dashboard evidence is permanent'); END"
            )
    return result
