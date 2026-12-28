"""Dashboard identities and append-only handling evidence, not production facts; no rulings here."""

import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from core.models.workbench_dashboard import MAX_BYTES, reject_query_too_large
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_dashboard_source_repo import rows

_SOURCE_FIELDS = ("item_ref", "category", "subject", "source", "risk", "navigation")
# 三份文本按一份逻辑文档 {"after":…,"before":…,"source":…} 计量，外壳字节一并计入。
_DOCUMENT_FRAME_BYTES = len('{"after":,"before":,"source":}')


@dataclass(frozen=True)
class EncodedHandlingChange:
    """One item's handling change as its state and history rows store it: its 5-column deterministic identity,
    the handling revision it was read at (0: no handling saved yet), the canonical before/after/source texts
    and the remark."""

    item_ref: str
    category: str
    batch_ref: Optional[str]
    task_ref: Optional[str]
    outsourcing_ref: Optional[str]
    revision: int
    before_text: str
    after_text: str
    source_text: str
    reason: Optional[str]


def encode_handling_change(
    item: Mapping[str, Any], identity: Mapping[str, Optional[str]], after: Mapping[str, Any]
) -> EncodedHandlingChange:
    """Encode the change of ``item``'s handling to ``after`` once, in the exact texts ``append`` stores; their logical
    document over ``MAX_BYTES`` UTF-8 bytes rejects (413). Reads nothing."""
    before_text, after_text = canonical_json(item["_handling"]), canonical_json(after)
    source_text = canonical_json({key: item[key] for key in _SOURCE_FIELDS})
    document_size = sum(len(value.encode("utf-8")) for value in (before_text, after_text, source_text))
    if document_size + _DOCUMENT_FRAME_BYTES > MAX_BYTES:
        reject_query_too_large()
    return EncodedHandlingChange(
        item["item_ref"],
        item["category"],
        identity["batch_ref"],
        identity["task_ref"],
        identity["outsourcing_ref"],
        item["handling_revision"],
        before_text,
        after_text,
        source_text,
        after["remark"],
    )


class WorkbenchDashboardRepository:
    def __init__(self, conn):
        self.conn = conn

    def stored_rows(self):
        """Stream identity and lightweight state fields directly from WorkbenchDashboardStates (no global cap, no origin blob)."""
        cursor = self.conn.execute(
            "SELECT item_ref,category,batch_ref,task_ref,outsourcing_ref,"
            "revision,handling_json,json_extract(origin_json, '$.subject') AS origin_subject "
            "FROM WorkbenchDashboardStates"
        )
        names = [column[0] for column in cursor.description]
        for raw in cursor:
            yield dict(zip(names, raw))

    def stored_origins_by_refs(self, item_refs):
        """Read immutable origin_json texts for one page's not-currently-evaluated items by primary key."""
        unique_refs = list(dict.fromkeys(item_refs))
        if not unique_refs:
            return {}
        return {
            row[0]: row[1]
            for row in self.conn.execute(
                "SELECT item_ref, origin_json FROM WorkbenchDashboardStates "
                "WHERE item_ref IN (SELECT value FROM json_each(?))",
                (json.dumps(unique_refs),),
            )
        }

    def stored_by_ref(self, item_ref):
        selected = rows(
            self.conn,
            "SELECT revision,handling_json,origin_json FROM WorkbenchDashboardStates WHERE item_ref=?",
            (item_ref,),
            limit=1,
        )
        return selected[0] if selected else None

    def history_rows(self, item_ref, size, offset):
        return rows(
            self.conn,
            "SELECT history_ref,sequence,action,before_json,after_json,source_json,reason,"
            "local_operator,recorded_at,receipt_ref FROM WorkbenchDashboardHistory "
            "WHERE item_ref=? ORDER BY sequence DESC LIMIT ? OFFSET ?",
            (item_ref, size, offset),
        )

    def append(self, change: EncodedHandlingChange, *, actor, action, request_key, receipt_ref, now):
        """Write ``change`` (``encode_handling_change``) as the item's next handling state and history row."""
        if not self.conn.in_transaction:
            raise RuntimeError("Dashboard persistence requires the command transaction")
        ref, stamp = change.item_ref, now.isoformat(timespec="seconds")
        # ``change.revision`` 是读快照里读到的处置版本；命令在写锁内核过库版本仍是那次读取时的版本（``write_stamp``），
        # 所以它就是当前版本。
        sequence = change.revision + 1
        self.conn.execute(
            "INSERT INTO WorkbenchDashboardStates("
            "item_ref,category,batch_ref,task_ref,outsourcing_ref,revision,handling_json,origin_json,updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(item_ref) DO UPDATE SET "
            "revision=excluded.revision,handling_json=excluded.handling_json,updated_at=excluded.updated_at",
            (
                ref,
                change.category,
                change.batch_ref,
                change.task_ref,
                change.outsourcing_ref,
                sequence,
                change.after_text,
                change.source_text,
                stamp,
            ),
        )
        history_ref = new_ref()
        self.conn.execute(
            "INSERT INTO WorkbenchDashboardHistory("
            "history_ref,item_ref,sequence,action,before_json,after_json,source_json,reason,"
            "local_operator,recorded_at,request_key,receipt_ref"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                history_ref,
                ref,
                sequence,
                action,
                change.before_text,
                change.after_text,
                change.source_text,
                change.reason,
                actor,
                stamp,
                request_key,
                receipt_ref,
            ),
        )
        return history_ref
