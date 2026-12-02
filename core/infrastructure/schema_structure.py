"""Structure facts shared only within one validation, before any DDL change."""

from __future__ import annotations

from functools import lru_cache
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

_DDL_TYPE_PREFIXES: Tuple[Tuple[str, str], ...] = (
    ("CREATE TABLE ", "table"),
    ("CREATE UNIQUE INDEX ", "index"),
    ("CREATE INDEX ", "index"),
    ("CREATE TRIGGER ", "trigger"),
    ("CREATE VIEW ", "view"),
)


def ddl_object_type(sql: str) -> str:
    lines = [line.strip() for line in sql.splitlines() if line.strip() and not line.strip().startswith("--")]
    normalized = " ".join(" ".join(lines).split()).upper()
    for prefix, obj_type in _DDL_TYPE_PREFIXES:
        if normalized.startswith(prefix):
            return obj_type
    raise ValueError("无法识别的 DDL 语句：" + sql.strip()[:80])


@lru_cache(maxsize=None)
def declared_objects(
    objects_fn: Callable[[], Dict[str, str]],
    canonical: Callable[[str], str],
) -> Tuple[Tuple[str, str, str], ...]:
    """按模块单次构造带类型声明 ``(obj_type, name, canonical_sql)``，供正向与反向核对共用。"""
    return tuple((ddl_object_type(sql), name, canonical(sql)) for name, sql in objects_fn().items())


class SchemaStructure:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.objects_by_key: Dict[Tuple[str, str], Optional[str]] = {
            (obj_type, name): sql
            for obj_type, name, sql in conn.execute("SELECT type, name, sql FROM sqlite_master")
        }

    def user_object_keys(self) -> FrozenSet[Tuple[str, str]]:
        """库内全部非 sqlite_* 内部保留对象的 (type, name) 集合。"""
        return frozenset(key for key in self.objects_by_key if not key[1].startswith("sqlite_"))


def contract_issues_for(
    structure: SchemaStructure,
    declared: Sequence[Tuple[str, str, str]],
    *,
    canonical: Callable[[str], str],
    missing_prefix: str,
    invalid_prefix: str,
) -> List[str]:
    """按 ``(type, name)`` 精确核对已声明对象是否缺失或 DDL 不一致。"""
    actual = structure.objects_by_key
    issues: List[str] = []
    for obj_type, name, expected_sql in declared:
        actual_sql = actual.get((obj_type, name))
        if actual_sql is None:
            issues.append(missing_prefix + name)
        elif canonical(actual_sql) != expected_sql:
            issues.append(invalid_prefix + name)
    return issues
