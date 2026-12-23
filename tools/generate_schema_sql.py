"""schema.sql 生成器：手写源只有 core/infrastructure 的 DDL 模块，schema.sql 是它们的导出物。

做法：在临时库中按 core/infrastructure/schema_registry.py 的登记顺序执行全部 DDL（含 SchemaVersion 表），
写入新库种子行并将 SchemaVersion 设为 CURRENT_SCHEMA_VERSION，通过 ensure_current_schema_contract
自检后，按 sqlite_master 的创建顺序导出全部 DDL。

用法：
    python -m tools.generate_schema_sql --check    # 与已提交的 schema.sql 逐字节比较，不等退出码 1
    python -m tools.generate_schema_sql --write    # 重新生成并覆盖 schema.sql
"""

from __future__ import annotations

import argparse
import difflib
import os
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional, Sequence

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.infrastructure.database import get_connection
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION, ensure_current_schema_contract
from core.infrastructure.schema_registry import DDL_SOURCES, SEED_STATEMENT_SOURCES
from tools.long_gate_paths import resolve_repo_root

HEADER = (
    "-- 本文件由 python -m tools.generate_schema_sql --write 生成：手写源是 core/infrastructure 的 DDL 模块，请勿手改。\n"
    "-- 校验：python -m tools.generate_schema_sql --check。\n"
)


def _initialize_baseline_connection(conn: sqlite3.Connection) -> None:
    """在已打开连接上按登记顺序写入全部 DDL、CURRENT_SCHEMA_VERSION 与种子行。"""
    for source in DDL_SOURCES:
        for sql in source().values():
            conn.execute(sql)
    conn.execute("INSERT INTO SchemaVersion (id, version) VALUES (1, ?)", (CURRENT_SCHEMA_VERSION,))
    for seed in SEED_STATEMENT_SOURCES:
        conn.execute(seed())
    conn.commit()


def build_baseline_database(work_dir: Path) -> Path:
    """直接由 DDL 模块构建 CURRENT_SCHEMA_VERSION 基线库。"""
    db_path = work_dir / "generated.db"
    conn = get_connection(str(db_path))
    try:
        _initialize_baseline_connection(conn)
    finally:
        conn.close()
    return db_path


def render_schema_sql(conn: sqlite3.Connection) -> str:
    ensure_current_schema_contract(conn)
    rows = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid").fetchall()
    version_ddl = next(sql for _kind, name, sql in rows if name == "SchemaVersion")
    parts: List[str] = [
        HEADER,
        "PRAGMA foreign_keys = ON;\n",
        version_ddl.strip() + ";\n",
        f"INSERT INTO SchemaVersion (id, version) VALUES (1, {CURRENT_SCHEMA_VERSION});\n",
    ]
    for _kind, name, sql in rows:
        if name == "SchemaVersion" or str(name).startswith("sqlite_"):
            continue
        parts.append(sql.strip() + ";\n")
    for source in SEED_STATEMENT_SOURCES:
        parts.append(source().strip() + "\n")
    return "".join(parts)


def generate_schema_text() -> str:
    conn = get_connection(":memory:")
    try:
        _initialize_baseline_connection(conn)
        return render_schema_sql(conn)
    finally:
        conn.close()


def _read(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="从 DDL 模块生成 schema.sql，或校验已提交文件是否与生成结果一致")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="逐字节比较生成结果与 --output 文件，不等退出码 1")
    mode.add_argument("--write", action="store_true", help="生成并覆盖 --output 文件")
    parser.add_argument(
        "--output", default=os.path.join(resolve_repo_root(), "schema.sql"), help="schema.sql 路径（默认仓库根）"
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    output = Path(args.output)
    generated = generate_schema_text()
    if args.write:
        with open(output, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(generated)
        print(f"[generate-schema-sql] 已写入 {output}（{generated.count(chr(10))} 行，v{CURRENT_SCHEMA_VERSION}）")
        return 0
    committed = _read(output)
    if committed == generated:
        print(f"[generate-schema-sql] {output} 与 DDL 模块导出结果一致（v{CURRENT_SCHEMA_VERSION}）")
        return 0
    diff = list(
        difflib.unified_diff(
            (committed or "").splitlines(),
            generated.splitlines(),
            fromfile=str(output),
            tofile="generated",
            lineterm="",
            n=2,
        )
    )
    print(
        f"[generate-schema-sql] {output} 与 DDL 模块导出结果不一致；请运行 --write 后提交。差异（前 60 行）：",
        file=sys.stderr,
    )
    for line in diff[:60]:
        print("  " + line, file=sys.stderr)
    if len(diff) > 60:
        print(f"  ... 其余 {len(diff) - 60} 行略", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
