"""Persistent workbench entity identity metadata; no business data rewrites."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Dict, List, Tuple

from core.models.enums import flag_check

RESOURCE_TABLES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "part": ("Parts", ("part_no",)),
    "op_type": ("OpTypes", ("op_type_id",)),
    "machine": ("Machines", ("machine_id",)),
    "operator": ("Operators", ("operator_id",)),
    "supplier": ("Suppliers", ("supplier_id",)),
    "material": ("Materials", ("material_id",)),
    "calendar": ("WorkCalendar", ("date",)),
    "operator_calendar": ("OperatorCalendar", ("operator_id", "date")),
    "batch": ("Batches", ("batch_id",)),
}

_TABLES = {
    "WorkbenchEntityRefs": f"""CREATE TABLE WorkbenchEntityRefs (
        ref TEXT PRIMARY KEY NOT NULL CHECK(length(ref) = 48 AND ref NOT GLOB '*[^0-9a-f]*'),
        kind TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(typeof(revision) = 'integer' AND revision > 0),
        active INTEGER NOT NULL DEFAULT 1 {flag_check("active")},
        created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
}
_INDEXES = {
    "idx_workbench_refs_active_key": "CREATE UNIQUE INDEX idx_workbench_refs_active_key ON WorkbenchEntityRefs(kind, entity_key) WHERE active = 1",
    "idx_workbench_refs_kind": "CREATE INDEX idx_workbench_refs_kind ON WorkbenchEntityRefs(kind, active)",
    "idx_workbench_batch_materials_material": "CREATE INDEX idx_workbench_batch_materials_material ON BatchMaterials(material_id)",
}


def entity_key_sql(columns: Tuple[str, ...], prefix: str) -> str:
    parts = [f'CAST({prefix}."{column}" AS TEXT)' for column in columns]
    if len(parts) == 1:
        return parts[0]
    return " || ':' || ".join(f"replace(replace({part}, '%', '%25'), ':', '%3A')" for part in parts)


def entity_key(*values: str) -> str:
    if not values or any(not isinstance(value, str) for value in values):
        raise ValueError("实体内部标识必须是字符串。")
    # SQLite length(TEXT) stops at NUL; delimiter escaping agrees across encodings.
    return (
        values[0] if len(values) == 1 else ":".join(value.replace("%", "%25").replace(":", "%3A") for value in values)
    )


def identity_triggers(
    kind: str,
    table: str,
    columns: Tuple[str, ...],
    *,
    update_columns: Tuple[str, ...] = (),
) -> Dict[str, str]:
    new, old = entity_key_sql(columns, "NEW"), entity_key_sql(columns, "OLD")
    update_clause = " OF " + ", ".join(f'"{column}"' for column in update_columns) if update_columns else ""
    stem = "wb_ref_" + kind
    return {
        stem + "_insert": f"""CREATE TRIGGER {stem}_insert AFTER INSERT ON "{table}" BEGIN
            INSERT INTO WorkbenchEntityRefs(ref, kind, entity_key)
                VALUES(lower(hex(randomblob(24))), '{kind}', {new});
        END""",
        stem + "_update": f"""CREATE TRIGGER {stem}_update AFTER UPDATE{update_clause} ON "{table}" BEGIN
            UPDATE WorkbenchEntityRefs SET entity_key = {new}, revision = revision + 1
                WHERE kind = '{kind}' AND entity_key = {old} AND active = 1;
        END""",
        stem + "_delete": f"""CREATE TRIGGER {stem}_delete AFTER DELETE ON "{table}" BEGIN
            UPDATE WorkbenchEntityRefs SET active = 0, revision = revision + 1
                WHERE kind = '{kind}' AND entity_key = {old} AND active = 1;
        END""",
    }


_PART_IDENTITY_UPDATE_COLUMNS: Tuple[str, ...] = (
    "part_no",
    "part_name",
    "route_raw",
    "route_parsed",
    "remark",
    "created_at",
    "updated_at",
)

_BATCH_IDENTITY_UPDATE_COLUMNS: Tuple[str, ...] = (
    "batch_id",
    "part_no",
    "part_name",
    "quantity",
    "due_date",
    "priority",
    "ready_status",
    "ready_date",
    "remark",
    "created_at",
    "updated_at",
    "plan_code",
)

_IDENTITY_UPDATE_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "part": _PART_IDENTITY_UPDATE_COLUMNS,
    "batch": _BATCH_IDENTITY_UPDATE_COLUMNS,
}

# 排除 source_confirmed_at / hours_confirmed_at，避免工种或供应商确认章误推零件修订。
_PART_OPERATION_TOUCH_UPDATE_COLUMNS: Tuple[str, ...] = (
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
)

_DIRECT_AGGREGATE_TOUCH_SPECS: Tuple[Tuple[str, str, Tuple[str, ...], Tuple[str, ...]], ...] = (
    ("batch", "BatchOperations", ("batch_id",), ()),
    ("batch", "BatchMaterials", ("batch_id",), ()),
    ("batch", "BatchQuantitySplits", ("source_batch_id", "child_batch_id"), ()),
    ("part", "PartOperations", ("part_no",), _PART_OPERATION_TOUCH_UPDATE_COLUMNS),
    ("part", "ExternalGroups", ("part_no",), ()),
)

_INDIRECT_AGGREGATE_TOUCH_SPECS: Tuple[Tuple[str, str, str, str, str], ...] = (
    ("batch", "BatchExternalContexts", "operation_id", "BatchOperations", "batch_id"),
    ("batch", "BatchMaterialStages", "requirement_id", "BatchMaterials", "batch_id"),
    ("batch", "BatchMaterialArrivals", "requirement_id", "BatchMaterials", "batch_id"),
)


def _aggregate_touch_triggers() -> Dict[str, str]:
    triggers: Dict[str, str] = {}
    for kind, table, key_columns, update_columns in _DIRECT_AGGREGATE_TOUCH_SPECS:
        stem = "wb_ref_touch_" + table.lower()
        update_clause = " OF " + ", ".join(f'"{col}"' for col in update_columns) if update_columns else ""
        for event, aliases in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            refs = [f'{alias}."{col}"' for alias in aliases for col in key_columns]
            predicate = f"entity_key = {refs[0]}" if len(refs) == 1 else f"entity_key IN ({', '.join(refs)})"
            clause = update_clause if event == "UPDATE" else ""
            triggers[
                f"{stem}_{event.lower()}"
            ] = f"""CREATE TRIGGER {stem}_{event.lower()} AFTER {event}{clause} ON "{table}" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE kind = '{kind}' AND {predicate} AND active = 1;
        END"""
    for kind, table, fk_column, parent_table, parent_key_column in _INDIRECT_AGGREGATE_TOUCH_SPECS:
        stem = "wb_ref_touch_" + table.lower()
        for event, aliases in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
            fk_refs = [f'{alias}."{fk_column}"' for alias in aliases]
            if len(fk_refs) == 1:
                predicate = f'entity_key = (SELECT "{parent_key_column}" FROM "{parent_table}" WHERE id = {fk_refs[0]})'
            else:
                predicate = f'entity_key IN (SELECT "{parent_key_column}" FROM "{parent_table}" WHERE id IN ({", ".join(fk_refs)}))'
            triggers[
                f"{stem}_{event.lower()}"
            ] = f"""CREATE TRIGGER {stem}_{event.lower()} AFTER {event} ON "{table}" BEGIN
            UPDATE WorkbenchEntityRefs SET revision = revision + 1
                WHERE kind = '{kind}' AND {predicate} AND active = 1;
        END"""
    return triggers


def metadata_objects() -> Dict[str, str]:
    objects = dict(_TABLES)
    objects.update(_INDEXES)
    for kind, (table, columns) in RESOURCE_TABLES.items():
        objects.update(
            identity_triggers(
                kind,
                table,
                columns,
                update_columns=_IDENTITY_UPDATE_COLUMNS.get(kind, ()),
            )
        )
    objects.update(_aggregate_touch_triggers())
    return objects


_WS_RE = re.compile(r"\s+")
_PUNCT_WS_RE = re.compile(r"\s*([(),])\s*")
_QUOTES = {"'": "'", '"': '"', "`": "`", "[": "]"}


def _strip_line_comments(sql: str) -> str:
    """去掉 `-- …` 行注释；引号（' " ` [ ]）里的 `--` 是字面量，原样保留。"""
    out: List[str] = []
    index, quote = 0, None
    while index < len(sql):
        char = sql[index]
        if quote is not None:
            out.append(char)
            if char == quote:
                quote = None
        elif char in _QUOTES:
            quote = _QUOTES[char]
            out.append(char)
        elif sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = len(sql) if newline < 0 else newline
            continue
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _split_top_level(body: str) -> List[str]:
    """按最外层逗号切开 CREATE TABLE 的列与约束定义（括号与引号内的逗号不算）。"""
    parts: List[str] = []
    depth, quote, start = 0, None, 0
    for index, char in enumerate(body):
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char == "[":
            quote = "]"
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(body[start:index].strip())
            start = index + 1
    parts.append(body[start:].strip())
    return [part for part in parts if part]


def _table_body_span(text: str) -> Tuple[int, int]:
    if text[:12].upper() == "CREATE TABLE":
        open_index, close_index = text.find("("), text.rfind(")")
        if 0 < open_index < close_index:
            return open_index + 1, close_index
    return -1, -1


@lru_cache(maxsize=2048)
def canonical_sql(sql: str) -> str:
    """DDL 文本规范化：去 SQL 注释、压空白与标点周围空白；CREATE TABLE 的列/约束按文本排序。"""
    # Only immutable SQL text is reused. Live schema/clock checks still read SQLite.
    text = _PUNCT_WS_RE.sub(r"\1", _WS_RE.sub(" ", _strip_line_comments(sql))).strip().rstrip(";").strip()
    start, end = _table_body_span(text)
    if start >= 0:
        text = text[:start] + ",".join(sorted(_split_top_level(text[start:end]))) + text[end:]
    return text
