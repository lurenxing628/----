"""Exact identity lookups and append-only copy origins in the caller transaction; no rulings here."""

import json

from core.shared.refs import new_ref

from .base_repo import BaseRepository


class WorkbenchTemplateLineageRepository(BaseRepository):
    def insert_instances(self, payloads):
        """批量插入 ``template_copy_payload`` / ``instance_copy_payload`` 给出的新工序，返回按输入顺序排列的新工序 ``id`` 列表。"""
        op_ids = []
        for payload in payloads:
            cursor = self.execute(
                "INSERT INTO BatchOperations ("
                + ",".join(payload)
                + ") VALUES ("
                + ",".join("?" for _ in payload)
                + ")",
                tuple(payload.values()),
            )
            op_ids.append(cursor.lastrowid)
        return op_ids

    def origin_rows(self, refs):
        if not refs:
            return []
        return self.fetchall(
            """SELECT o.lineage_ref, o.operation_ref, o.template_operation_ref,
                      o.template_revision, o.source_eligible, o.instance_modified
               FROM json_each(?) AS j
               CROSS JOIN WorkbenchTemplateLineageOrigins o ON o.operation_ref = j.value""",
            (json.dumps(list(refs)),),
        )

    def append_origin(self, operation_ref, template_operation_ref, template_revision, *, source_eligible) -> None:
        row = {
            "lineage_ref": new_ref(),
            "operation_ref": operation_ref,
            "template_operation_ref": template_operation_ref,
            "template_revision": template_revision,
            "source_eligible": int(source_eligible),
        }
        self.conn.execute(
            "INSERT INTO WorkbenchTemplateLineageOrigins ("
            + ",".join(row)
            + ") VALUES ("
            + ",".join("?" for _ in row)
            + ")",
            tuple(row.values()),
        )
