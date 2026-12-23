"""Append-only calibration adoption history; current template hours remain revisable."""

from core.models.enums import demand_us_check, nullable_demand_us_check

ADOPTIONS = "WorkbenchCalibrationAdoptions"
_REF = "TEXT NOT NULL CHECK(length({0})=48 AND {0} NOT GLOB '*[^0-9a-f]*')"


def _immutable_triggers(table, stem):
    result = {}
    for event in ("update", "delete"):
        name = stem + "_no_" + event
        result[name] = (
            "CREATE TRIGGER "
            + name
            + " BEFORE "
            + event.upper()
            + " ON "
            + table
            + " BEGIN SELECT RAISE(ABORT,'calibration adoption is immutable'); END"
        )
    return result


def objects():
    result = {
        ADOPTIONS: """CREATE TABLE WorkbenchCalibrationAdoptions (
            adoption_ref """
        + _REF.format("adoption_ref")
        + """ PRIMARY KEY,
            template_operation_ref TEXT NOT NULL REFERENCES WorkbenchEntityRefs(ref),
            request_key TEXT NOT NULL UNIQUE,
            template_revision_before INTEGER NOT NULL CHECK(typeof(template_revision_before)='integer' AND template_revision_before>0),
            template_revision_after INTEGER NOT NULL CHECK(typeof(template_revision_after)='integer' AND template_revision_after>=template_revision_before),
            old_unit_us INTEGER """
        + nullable_demand_us_check("old_unit_us")
        + """,
            new_unit_us INTEGER NOT NULL """
        + demand_us_check("new_unit_us")
        + """,
            reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
            declared_operator TEXT NOT NULL CHECK(length(trim(declared_operator)) BETWEEN 1 AND 100),
            application_operator TEXT NOT NULL CHECK(length(trim(application_operator)) BETWEEN 1 AND 512),
            adopted_at TEXT NOT NULL, generated_at TEXT NOT NULL,
            method_version TEXT NOT NULL,
            sample_count INTEGER NOT NULL CHECK(typeof(sample_count)='integer' AND sample_count BETWEEN 5 AND 20),
            evidence_json TEXT NOT NULL, template_before TEXT NOT NULL, template_after TEXT NOT NULL,
            FOREIGN KEY(request_key) REFERENCES WorkbenchCommandReceipts(request_key) DEFERRABLE INITIALLY DEFERRED
        )""",
        "idx_wb_calibration_adoption_template": "CREATE INDEX idx_wb_calibration_adoption_template "
        "ON WorkbenchCalibrationAdoptions(template_operation_ref)",
    }
    result.update(_immutable_triggers(ADOPTIONS, "wb_calibration_adoption"))
    return result
