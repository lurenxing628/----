"""Dashboard identities and append-only handling evidence, not production facts; no rulings here."""

import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from core.models.workbench_dashboard import MAX_BYTES, reject_query_too_large
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_dashboard_source_repo import rows

_ANCHOR_COLUMNS = {
    "delivery": "batch_ref",
    "material": "batch_ref",
    "actual": "task_ref",
    "downtime": "task_ref",
    "external": "outsourcing_ref",
}

_SOURCE_FIELDS = ("item_ref", "category", "subject", "source", "risk", "navigation")
# 三份文本按一份逻辑文档 {"after":…,"before":…,"source":…} 计量，外壳字节一并计入。
_DOCUMENT_FRAME_BYTES = len('{"after":,"before":,"source":}')


@dataclass(frozen=True)
class EncodedHandlingChange:
    """One item's handling change as its state and history rows store it: the handling revision it was read at (0:
    no handling saved yet), the canonical before/after/source texts and the remark."""

    item_ref: str
    revision: int
    before_text: str
    after_text: str
    source_text: str
    reason: Optional[str]


def encode_handling_change(item: Mapping[str, Any], after) -> EncodedHandlingChange:
    """Encode the change of ``item``'s handling to ``after`` once, in the exact texts ``append`` stores; their logical
    document over ``MAX_BYTES`` UTF-8 bytes rejects (413). Reads nothing."""
    before_text, after_text = canonical_json(item["_handling"]), canonical_json(after)
    source_text = canonical_json({key: item[key] for key in _SOURCE_FIELDS})
    document_size = sum(len(value.encode("utf-8")) for value in (before_text, after_text, source_text))
    if document_size + _DOCUMENT_FRAME_BYTES > MAX_BYTES:
        reject_query_too_large()
    return EncodedHandlingChange(
        item["item_ref"], item["_guard"]["revision"], before_text, after_text, source_text, after["remark"]
    )


class WorkbenchDashboardRepository:
    def __init__(self, conn):
        self.conn = conn

    def mappings(self, category, refs):
        """{anchor ref: item row} for the category; the service decides whether every ref is mapped."""
        column = _ANCHOR_COLUMNS[category]
        if not refs:
            return {}
        cat_sql = "+category=?" if category == "external" else "category=?"
        selected = rows(
            self.conn,
            f"SELECT * FROM WorkbenchDashboardItems WHERE {cat_sql} AND {column} IN (SELECT value FROM json_each(?))",
            (category, json.dumps(list(refs))),
        )
        return {row[column]: row for row in selected}

    def external_items(self, limit):
        """All external item identities ordered by item_ref; reads limit+1 rows."""
        return rows(
            self.conn,
            "SELECT * FROM WorkbenchDashboardItems WHERE category='external' ORDER BY item_ref LIMIT ?",
            (limit + 1,),
        )

    def stored_rows(self, limit):
        """Stream identity and raw state bodies in one read."""
        cursor = self.conn.execute(
            "SELECT i.*,s.revision AS _state_revision,s.handling_json AS _state_handling_json,"
            "s.origin_json AS _state_origin_json,s.updated_at AS _state_updated_at "
            "FROM WorkbenchDashboardStates s JOIN WorkbenchDashboardItems i ON i.item_ref=s.item_ref "
            "ORDER BY i.item_ref LIMIT ?",
            (limit + 1,),
        )
        names = [column[0] for column in cursor.description]
        identity_columns = names[:names.index("_state_revision")]
        for raw in cursor:
            selected = dict(zip(names, raw))
            identity = {name: selected[name] for name in identity_columns}
            yield {
                **identity,
                "revision": selected["_state_revision"],
                "handling_json": selected["_state_handling_json"],
                "origin_json": selected["_state_origin_json"],
                "updated_at": selected["_state_updated_at"],
                "_identity": identity,
            }

    def item_by_ref(self, item_ref):
        selected = rows(
            self.conn,
            "SELECT * FROM WorkbenchDashboardItems WHERE item_ref=?",
            (item_ref,),
            limit=1,
        )
        return selected[0] if selected else None

    def stored_by_ref(self, item_ref):
        selected = rows(
            self.conn,
            "SELECT * FROM WorkbenchDashboardStates WHERE item_ref=?",
            (item_ref,),
            limit=1,
        )
        return selected[0] if selected else None

    def history_rows(self, item_ref, size, offset):
        return rows(
            self.conn,
            "SELECT h.history_ref,h.sequence,h.action,h.before_json,h.after_json,h.source_json,h.reason,"
            "h.local_operator,h.recorded_at,c.receipt_ref FROM WorkbenchDashboardHistory h "
            "JOIN WorkbenchCommandReceipts c ON c.request_key=h.request_key "
            "WHERE h.item_ref=? ORDER BY h.sequence DESC LIMIT ? OFFSET ?",
            (item_ref, size, offset),
        )

    def append(self, change: EncodedHandlingChange, *, actor, action, request_key, now):
        """Write ``change`` (``encode_handling_change``) as the item's next handling state and history row."""
        if not self.conn.in_transaction:
            raise RuntimeError("Dashboard persistence requires the command transaction")
        ref, stamp = change.item_ref, now.isoformat(timespec="seconds")
        # ``change.revision`` 是读快照里读到的处置版本；命令在写锁内核过库版本仍是那次读取时的版本（``write_stamp``），
        # 所以它就是当前版本。
        sequence = change.revision + 1
        if change.revision:
            self.conn.execute(
                "UPDATE WorkbenchDashboardStates SET revision=?,handling_json=?,updated_at=? WHERE item_ref=?",
                (sequence, change.after_text, stamp, ref),
            )
        else:
            self.conn.execute(
                "INSERT INTO WorkbenchDashboardStates(item_ref,revision,handling_json,origin_json,updated_at) VALUES (?,?,?,?,?)",
                (ref, sequence, change.after_text, change.source_text, stamp),
            )
        history_ref = new_ref()
        self.conn.execute(
            "INSERT INTO WorkbenchDashboardHistory(history_ref,item_ref,sequence,action,before_json,after_json,source_json,reason,local_operator,recorded_at,request_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (history_ref, ref, sequence, action, change.before_text, change.after_text, change.source_text, change.reason,
             actor, stamp, request_key),
        )
        return history_ref
