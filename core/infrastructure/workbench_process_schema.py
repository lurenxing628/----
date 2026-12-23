"""Template row identities only."""

from __future__ import annotations

from typing import Dict, Tuple

from .workbench_metadata_schema import identity_triggers

PROCESS_ENTITY_TABLES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "template_operation": ("PartOperations", ("id",)),
    "template_external_group": ("ExternalGroups", ("group_id",)),
}
_UPDATE_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "template_operation": (
        "id",
        "part_no",
        "seq",
        "op_type_id",
        "op_type_name",
        "source",
        "supplier_id",
        "ext_us",
        "ext_group_id",
        "setup_us",
        "unit_us",
        "status",
        "created_at",
    ),
}
_INDEXES = {
    "idx_part_operations_ext_group": "CREATE INDEX idx_part_operations_ext_group ON PartOperations(ext_group_id)",
    "idx_part_operations_part_status": "CREATE INDEX idx_part_operations_part_status ON PartOperations(part_no, status)",
}


def process_objects() -> Dict[str, str]:
    objects = dict(_INDEXES)
    for kind, (table, columns) in PROCESS_ENTITY_TABLES.items():
        objects.update(
            identity_triggers(
                kind,
                table,
                columns,
                update_columns=_UPDATE_COLUMNS.get(kind, ()),
            )
        )
    return objects
