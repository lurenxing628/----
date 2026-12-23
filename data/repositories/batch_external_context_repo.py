"""Read and write the exact external context captured for one operation."""

import json

from .base_repo import BaseRepository

TEMPLATE_COLUMNS = (
    "operation_id",
    "part_no",
    "sequence",
    "template_operation_id",
    "template_status",
    "group_id",
    "start_sequence",
    "end_sequence",
    "merge_mode",
    "total_us",
    "supplier_id",
    "group_ref",
    "template_operation_ref",
)
_CONTEXT_COLUMNS = TEMPLATE_COLUMNS[1:]
COPY_COLUMNS = TEMPLATE_COLUMNS + ("origin", "captured_at")


class BatchExternalContextRepository(BaseRepository):
    def for_operations(self, operation_ids):
        return self.fetchall(
            "SELECT * FROM BatchExternalContexts WHERE operation_id IN (SELECT value FROM json_each(?)) ORDER BY operation_id",
            (json.dumps(list(operation_ids)),),
        )

    def insert_template_context(self, operation_id, context):
        self.execute(
            "INSERT INTO BatchExternalContexts ("
            + ",".join(COPY_COLUMNS)
            + ") VALUES ("
            + ",".join("?" for _ in TEMPLATE_COLUMNS)
            + ",'template_copy',CURRENT_TIMESTAMP)",
            (operation_id, *(context[key] for key in _CONTEXT_COLUMNS)),
        )

    def copy_captured(self, source, destination_id):
        self.execute(
            "INSERT INTO BatchExternalContexts ("
            + ",".join(COPY_COLUMNS)
            + ") VALUES ("
            + ",".join("?" for _ in COPY_COLUMNS)
            + ")",
            (destination_id, *(source[key] for key in _CONTEXT_COLUMNS), "instance_copy", source["captured_at"]),
        )
