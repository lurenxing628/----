"""Immutable template lineage origins and O(1) one-way instance modification flags."""

from core.models.enums import flag_check

_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"
_MODIFIED_OPERATION_COLUMNS = (
    "supplier_id",
    "setup_us",
    "unit_us",
    "ext_us",
)


def _source_triggers():
    current_ref = "(SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=CAST(OLD.id AS TEXT))"
    changed = " OR ".join(f"OLD.{key} IS NOT NEW.{key}" for key in _MODIFIED_OPERATION_COLUMNS)
    return {
        "wb_lineage_operation_update": (
            f"CREATE TRIGGER wb_lineage_operation_update BEFORE UPDATE ON BatchOperations "
            f"WHEN {changed} BEGIN "
            f"UPDATE WorkbenchTemplateLineageOrigins SET instance_modified=1 "
            f"WHERE operation_ref={current_ref} AND instance_modified=0; END"
        ),
        "wb_lineage_batch_change": (
            "CREATE TRIGGER wb_lineage_batch_change AFTER UPDATE ON Batches "
            "WHEN OLD.quantity IS NOT NEW.quantity BEGIN "
            "UPDATE WorkbenchTemplateLineageOrigins SET instance_modified=1 "
            "WHERE instance_modified=0 AND operation_ref IN ("
            "SELECT r.ref FROM BatchOperations o JOIN WorkbenchPlanSourceRefs r "
            "ON r.active=1 AND r.source_key=CAST(o.id AS TEXT) "
            "WHERE o.batch_id=NEW.batch_id); END"
        ),
    }


def template_lineage_objects():
    objects = {
        "WorkbenchTemplateLineageOrigins": """CREATE TABLE WorkbenchTemplateLineageOrigins (
            lineage_ref """
        + _REF.format("lineage_ref")
        + """ PRIMARY KEY,
            operation_ref TEXT NOT NULL UNIQUE,
            template_operation_ref TEXT NOT NULL,
            template_revision INTEGER NOT NULL CHECK(typeof(template_revision)='integer' AND template_revision>0),
            source_eligible INTEGER NOT NULL """
        + flag_check("source_eligible")
        + """,
            instance_modified INTEGER NOT NULL DEFAULT 0 """
        + flag_check("instance_modified")
        + """,
            FOREIGN KEY(operation_ref) REFERENCES WorkbenchPlanSourceRefs(ref),
            FOREIGN KEY(template_operation_ref) REFERENCES WorkbenchEntityRefs(ref)
        )""",
        "idx_wb_lineage_template_revision": (
            "CREATE INDEX idx_wb_lineage_template_revision "
            "ON WorkbenchTemplateLineageOrigins(template_operation_ref,template_revision)"
        ),
    }
    objects.update(_source_triggers())
    objects["wb_lineage_origin_no_update"] = (
        "CREATE TRIGGER wb_lineage_origin_no_update BEFORE UPDATE ON WorkbenchTemplateLineageOrigins "
        "WHEN NEW.lineage_ref IS NOT OLD.lineage_ref "
        "OR NEW.operation_ref IS NOT OLD.operation_ref "
        "OR NEW.template_operation_ref IS NOT OLD.template_operation_ref "
        "OR NEW.template_revision IS NOT OLD.template_revision "
        "OR NEW.source_eligible IS NOT OLD.source_eligible "
        "OR OLD.instance_modified != 0 OR NEW.instance_modified != 1 "
        "BEGIN SELECT RAISE(ABORT,'template lineage is append-only'); END"
    )
    objects["wb_lineage_origin_no_delete"] = (
        "CREATE TRIGGER wb_lineage_origin_no_delete BEFORE DELETE ON WorkbenchTemplateLineageOrigins "
        "BEGIN SELECT RAISE(ABORT,'template lineage is append-only'); END"
    )
    return objects
