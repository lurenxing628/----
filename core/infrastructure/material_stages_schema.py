"""Stage bindings and dated batch allocations, separate from general stock."""

from core.models.enums import exact_qty_columns_sql, positive_count_check


def objects():
    return {
        "BatchMaterialStages": """CREATE TABLE BatchMaterialStages (
            requirement_id INTEGER PRIMARY KEY REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            operation_id INTEGER NOT NULL REFERENCES BatchOperations(id) ON DELETE RESTRICT)""",
        "idx_material_stage_operation": "CREATE INDEX idx_material_stage_operation ON BatchMaterialStages(operation_id)",
        "batch_material_stages_same_batch_insert": """CREATE TRIGGER batch_material_stages_same_batch_insert
            BEFORE INSERT ON BatchMaterialStages
            WHEN (SELECT batch_id FROM BatchMaterials WHERE id = NEW.requirement_id)
              <> (SELECT batch_id FROM BatchOperations WHERE id = NEW.operation_id)
            BEGIN SELECT RAISE(ABORT, 'material stage must bind requirement and operation of the same batch'); END""",
        "batch_material_stages_same_batch_update": """CREATE TRIGGER batch_material_stages_same_batch_update
            BEFORE UPDATE OF requirement_id, operation_id ON BatchMaterialStages
            WHEN (SELECT batch_id FROM BatchMaterials WHERE id = NEW.requirement_id)
              <> (SELECT batch_id FROM BatchOperations WHERE id = NEW.operation_id)
            BEGIN SELECT RAISE(ABORT, 'material stage must bind requirement and operation of the same batch'); END""",
        "BatchMaterialArrivals": f"""CREATE TABLE BatchMaterialArrivals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requirement_id INTEGER NOT NULL REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            arrival_date TEXT NOT NULL,
            {exact_qty_columns_sql("qty_", positive=True)},
            origin_id INTEGER CHECK(origin_id IS NULL OR (typeof(origin_id) = 'integer' AND origin_id > 0)))""",
        "idx_material_arrival_requirement": "CREATE INDEX idx_material_arrival_requirement ON BatchMaterialArrivals(requirement_id)",
        "BatchQuantitySplits": f"""CREATE TABLE BatchQuantitySplits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_batch_id TEXT NOT NULL REFERENCES Batches(batch_id),
            child_batch_id TEXT NOT NULL UNIQUE REFERENCES Batches(batch_id),
            original_quantity INTEGER NOT NULL {positive_count_check("original_quantity")},
            split_quantity INTEGER NOT NULL {positive_count_check("split_quantity")},
            allocation_date TEXT NOT NULL CHECK(allocation_date >= '0001-01-01' AND date(allocation_date, '+0 days') IS allocation_date),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK(split_quantity < original_quantity),
            CHECK(source_batch_id <> child_batch_id))""",
        "idx_batch_quantity_splits_source": "CREATE INDEX idx_batch_quantity_splits_source ON BatchQuantitySplits(source_batch_id)",
    }
