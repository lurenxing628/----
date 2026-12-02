"""Stage bindings and dated batch allocations, separate from general stock."""

from core.models.enums import positive_amount_check


def objects():
    return {
        "BatchMaterialStages": """CREATE TABLE BatchMaterialStages (
            requirement_id INTEGER PRIMARY KEY REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            operation_id INTEGER NOT NULL REFERENCES BatchOperations(id) ON DELETE RESTRICT)""",
        "BatchMaterialArrivals": f"""CREATE TABLE BatchMaterialArrivals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requirement_id INTEGER NOT NULL REFERENCES BatchMaterials(id) ON DELETE CASCADE,
            arrival_date TEXT NOT NULL,
            quantity REAL NOT NULL {positive_amount_check('quantity')})""",
        "idx_material_arrival_requirement": "CREATE INDEX idx_material_arrival_requirement ON BatchMaterialArrivals(requirement_id)",
        "BatchQuantitySplits": """CREATE TABLE BatchQuantitySplits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_batch_id TEXT NOT NULL REFERENCES Batches(batch_id),
            child_batch_id TEXT NOT NULL UNIQUE REFERENCES Batches(batch_id),
            original_quantity INTEGER NOT NULL,
            split_quantity INTEGER NOT NULL,
            allocation_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "idx_batch_quantity_splits_source": "CREATE INDEX idx_batch_quantity_splits_source ON BatchQuantitySplits(source_batch_id)",
    }
