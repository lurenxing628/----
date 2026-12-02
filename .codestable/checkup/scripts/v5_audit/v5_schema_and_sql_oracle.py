"""V5 模块 1：SQLite 3.35.5 全 Schema/触发器/FK/CHECK 零误报门禁 + 精准 EQP + 调用点 SQL 结果形状神谕（100% 内存只读隔离）。"""
from __future__ import annotations

import ast
import copy
import enum
import importlib
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

from core.infrastructure.schema_registry import DDL_SOURCES, SEED_STATEMENT_SOURCES  # noqa: E402
from core.infrastructure.sqlite_udf import configure_connection  # noqa: E402

REPO_ROOT = common.REPO_ROOT
OUT_DIR = common.OUT_DIR
MAX_VARIANTS = 32
MAX_INTERNAL_VARIANTS = 48
MAX_LOOP_ITEMS = 32

SQL_CALL_METHODS = frozenset({
    "execute",
    "executemany",
    "executescript",
    "fetchone",
    "fetchall",
    "fetchvalue",
    "iter_rows",
})

NON_SQL_RECEIVER_NAMES = frozenset({
    "commands",
    "command_service",
    "service",
    "worker",
    "host",
    "ws",
    "sheet",
    "worksheet",
    "wb",
})

NON_SQL_KWARGS = frozenset({
    "request_key",
    "action",
    "intent",
    "guard",
    "mutate",
    "admit_claim",
    "values_only",
    "min_row",
    "max_row",
})

SQL_KEYWORDS = frozenset({
    "SELECT", "FROM", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS",
    "FULL", "NATURAL", "ON", "USING", "GROUP", "ORDER", "BY", "HAVING", "LIMIT",
    "OFFSET", "UNION", "INTERSECT", "EXCEPT", "ALL", "DISTINCT", "AS", "AND", "OR",
    "NOT", "IN", "IS", "NULL", "CASE", "WHEN", "THEN", "ELSE", "END", "SET",
    "VALUES", "INTO", "WINDOW", "FILTER", "OVER", "PARTITION", "ASC", "DESC",
    "NULLS", "FIRST", "LAST", "INDEXED",
})

NUMERIC_TYPE_TOKENS = ("INT", "REAL", "NUM", "FLOA", "DOUB", "DEC")
NUMERIC_COL_SUFFIXES = ("_id", "_us", "_qty", "_count", "_hours", "_days", "_flag", "_ord", "_seq")
NUMERIC_COL_EXACT = frozenset({
    "id", "version", "seq", "revision", "active", "voided", "locked", "arranged",
    "deferred", "is_remaining", "is_point_event", "is_rest", "ordinal", "sequence",
    "history_count", "quantity", "remaining_quantity", "batch_quantity", "stock_qty",
    "setup_hours", "unit_hours", "ext_days", "total_days", "default_days",
    "start_us", "end_us", "occurred_us", "start_seq", "end_seq", "singleton",
    "end_includes_point", "gantt_node_count", "op_count", "batch_count",
    "source_eligible", "instance_modified", "skills_declared",
    "report_no_generated", "rowid",
})

# Small config / calendar / resource catalog tables classified by schema role (data-driven)
_CONFIG_KEY_COLS = frozenset({"config_key", "job_key", "source_key"})
_CALENDAR_NAME_TOKENS = ("Calendar", "ShiftPattern", "ShiftProfile")
_RESOURCE_CATALOG_TABLES = frozenset({
    "OpTypes", "Machines", "Operators", "Suppliers",
    "MachineOpTypes", "OperatorMachine", "OperatorSkill",
    "WorkbenchOpTypePolicies", "WorkbenchMachineGroups", "WorkbenchMachineGroupMembers",
    "WorkbenchOperatorProfiles", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes",
})
_MASTER_TEMPLATE_ROOTS = frozenset({"Parts", "Materials"})


def load_v5_changed_set() -> Set[str]:
    return common.load_w1_w4_changed_set()


# ==============================================================================
# 1. SQL Tokenizer & Helpers (reused across Schema CHECK, Triggers, EQP, Lineage)
# ==============================================================================

def _scan_sql_tokens(sql: str) -> List[Tuple[str, str]]:
    """Lightweight SQL lexer yielding (kind, text) tokens, stripping comments."""
    tokens: List[Tuple[str, str]] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(("STR", sql[i:j]))
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(("DIDENT", sql[i:j]))
            i = j
            continue
        if ch == "?":
            j = i + 1
            while j < n and sql[j].isdigit():
                j += 1
            tokens.append(("QPARAM", sql[i:j]))
            i = j
            continue
        if ch in (":", "@", "$") and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            j = i + 2
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            tokens.append(("NPARAM", sql[i:j]))
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            tokens.append(("WORD", sql[i:j]))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isdigit() or sql[j] == "."):
                j += 1
            tokens.append(("NUM", sql[i:j]))
            i = j
            continue
        tokens.append(("PUNCT", ch))
        i += 1
    return tokens


def _unquote_ident(tok: Tuple[str, str]) -> str:
    k, txt = tok
    if k == "DIDENT" and len(txt) >= 2 and txt[0] == '"' and txt[-1] == '"':
        return txt[1:-1].replace('""', '"')
    return txt


def _unquote_str(tok: Tuple[str, str]) -> str:
    txt = tok[1]
    if len(txt) >= 2 and txt[0] == "'" and txt[-1] == "'":
        return txt[1:-1].replace("''", "'")
    return txt


def _strip_sql_leading_comments(sql: str) -> str:
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl == -1 else s[nl + 1:].lstrip()
        elif s.startswith("/*"):
            end = s.find("*/")
            s = "" if end == -1 else s[end + 2:].lstrip()
        else:
            break
    return s


# ==============================================================================
# 2. Strict SQLite 3.35.5 Setup, Schema + FK + CHECK + Trigger Introspection
# ==============================================================================

def _scan_table_write_evidence(
    prod_files: Sequence[str], known_tables: Set[str]
) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """Statically scan executemany and INSERT targets across production files."""
    many_writes: Dict[str, Set[str]] = defaultdict(set)
    insert_writes: Dict[str, Set[str]] = defaultdict(set)

    ins_re = re.compile(r"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?", re.IGNORECASE)
    dml_re = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?", re.IGNORECASE)

    for rel in prod_files:
        src = common.read_source(rel)
        for m in ins_re.finditer(src):
            tbl = m.group(1)
            if tbl in known_tables:
                insert_writes[tbl].add(rel)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue
        mod_strings: Dict[str, str] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                seg = ast.get_source_segment(src, stmt.value) or ""
                mod_strings[stmt.targets[0].id] = seg
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "executemany":
                seg = ast.get_source_segment(src, node) or ""
                for m in dml_re.finditer(seg):
                    tbl = m.group(1)
                    if tbl in known_tables:
                        many_writes[tbl].add(rel)
                if node.args and isinstance(node.args[0], ast.Name):
                    const_seg = mod_strings.get(node.args[0].id, "")
                    for m in dml_re.finditer(const_seg):
                        tbl = m.group(1)
                        if tbl in known_tables:
                            many_writes[tbl].add(rel)

    return (
        {t: sorted(fs) for t, fs in many_writes.items()},
        {t: sorted(fs) for t, fs in insert_writes.items()},
    )


def _extract_check_constraints(tname: str, create_sql: str, col_names: Set[str]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Extract all CHECK(...) clauses and string-enum column domains from CREATE TABLE DDL."""
    checks: List[str] = []
    # Map (col, case_insensitive) -> set of allowed string literals
    enum_union: Dict[Tuple[str, bool], Set[str]] = defaultdict(set)

    check_re = re.compile(r"\bCHECK\s*\(", re.IGNORECASE)
    for m in check_re.finditer(create_sql):
        i = m.end() - 1
        depth = 0
        j = i
        in_str = False
        while j < len(create_sql):
            ch = create_sql[j]
            if ch == "'":
                if in_str and j + 1 < len(create_sql) and create_sql[j + 1] == "'":
                    j += 2
                    continue
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
            j += 1
        expr = " ".join(create_sql[m.start():j].split())
        checks.append(expr)

        # Tokenize inner check expression to find `col IN ('a', 'b', ...)` or `LOWER(col) IN ('a', 'b', ...)`
        inner_sql = create_sql[m.end():j - 1]
        toks = _scan_sql_tokens(inner_sql)
        idx = 0
        while idx < len(toks):
            col_name: Optional[str] = None
            ci = False
            in_pos = -1

            # Pattern A: LOWER(col) IN (...)
            if (
                idx + 5 < len(toks)
                and toks[idx][0] == "WORD" and toks[idx][1].upper() == "LOWER"
                and toks[idx + 1] == ("PUNCT", "(")
                and toks[idx + 2][0] in ("WORD", "DIDENT")
                and toks[idx + 3] == ("PUNCT", ")")
                and toks[idx + 4][0] == "WORD" and toks[idx + 4][1].upper() == "IN"
                and toks[idx + 5] == ("PUNCT", "(")
            ):
                cand = _unquote_ident(toks[idx + 2])
                if cand in col_names:
                    col_name = cand
                    ci = True
                    in_pos = idx + 5
            # Pattern B: col IN (...) (reject preceded by `(` of typeof(col)!)
            elif (
                idx + 2 < len(toks)
                and toks[idx][0] in ("WORD", "DIDENT")
                and toks[idx + 1][0] == "WORD" and toks[idx + 1][1].upper() == "IN"
                and toks[idx + 2] == ("PUNCT", "(")
            ):
                # Ensure not `typeof(col)` -> tokens would be `)` before `IN`, already excluded since toks[idx] is WORD/DIDENT
                cand = _unquote_ident(toks[idx])
                if cand in col_names:
                    col_name = cand
                    ci = False
                    in_pos = idx + 2

            if col_name is not None and in_pos != -1:
                k = in_pos + 1
                vals: List[str] = []
                all_str = True
                while k < len(toks) and toks[k] != ("PUNCT", ")"):
                    if toks[k] == ("PUNCT", ","):
                        k += 1
                        continue
                    if toks[k][0] == "STR":
                        vals.append(_unquote_str(toks[k]))
                    else:
                        all_str = False
                        break
                    k += 1
                if all_str and vals:
                    for v in vals:
                        enum_union[(col_name, ci)].add(v.lower() if ci else v)
                idx = k + 1
                continue
            idx += 1

    enums_out: List[Dict[str, Any]] = []
    for (col_name, ci), val_set in sorted(enum_union.items()):
        if len(val_set) >= 2:
            enums_out.append({
                "table": tname,
                "column": col_name,
                "allowed_values": sorted(val_set),
                "case_insensitive": ci,
            })
    return checks, enums_out


def _classify_table_tier_data_driven(
    tname: str,
    meta: Dict[str, Any],
    fk_parents: Dict[str, Set[str]],
    fk_children: Dict[str, Set[str]],
) -> Tuple[str, str]:
    """
    Data-driven 3-tier classification:
      - `dim_config`: true singleton clocks/defaults, key-value configs, calendars/shifts, small resource catalogs
      - `master_template`: medium-cardinality engineering master/template data (Parts, PartOperations, ExternalGroups, PartMaterials, Materials)
      - `fact`: transactional / append-only / high-growth operational tables (incl. ScheduleVersionSeq!)
    """
    cols = meta["columns"]
    create_sql = meta["create_sql"]
    is_singleton = meta["is_singleton"]
    many_files = meta["executemany_files"]
    insert_files = meta["insert_files"]

    # 1. True singleton / clock tables (NEVER ScheduleVersionSeq!)
    if is_singleton:
        return "dim_config", "schema_singleton_check_constraint"

    # 2. Key-value config / job state / revision clock tables
    if any(c in cols for c in _CONFIG_KEY_COLS) and tname != "WorkbenchPlanSourceRefs":
        return "dim_config", f"key_value_config_or_revision_table({', '.join(sorted(c for c in _CONFIG_KEY_COLS if c in cols))})"

    # 3. Calendar & shift pattern dimension tables
    if any(tok in tname for tok in _CALENDAR_NAME_TOKENS):
        return "dim_config", "calendar_or_shift_dimension"

    # 4. Small resource / policy catalog tables (OpTypes, Machines, Operators, Suppliers, join/profile catalogs)
    if tname in _RESOURCE_CATALOG_TABLES:
        children = sorted(fk_children.get(tname, set()))
        if children:
            return "dim_config", f"resource_catalog_dim(referenced_by={len(children)}_tables)"
        return "dim_config", "resource_catalog_dim"

    # 5. Master / template data (Parts, PartOperations, ExternalGroups, PartMaterials, Materials)
    parents = fk_parents.get(tname, set())
    children = fk_children.get(tname, set())
    if tname in _MASTER_TEMPLATE_ROOTS:
        return "master_template", f"engineering_master_root(referenced_by={','.join(sorted(children)[:4])})"
    if tname == "PartMaterials" or ("Parts" in parents and not tname.startswith("Batch")):
        return "master_template", f"template_child_of(Parts; fk_parents={','.join(sorted(parents))})"

    # 6. Transactional / high-growth fact tables (data-driven signals)
    signals: List[str] = []
    if re.search(r"\bAUTOINCREMENT\b", create_sql, re.IGNORECASE):
        signals.append("autoincrement_append_only")
    if any(c in cols for c in ("created_at", "created_at_utc", "recorded_at", "updated_at", "log_time", "occurred_us", "schedule_time")):
        signals.append("timestamped_transactional")
    if any(c in cols for c in ("batch_id", "batch_ref", "run_ref", "draft_ref", "scenario_ref", "report_ref", "outsourcing_ref", "item_ref", "version", "operation_ref")):
        signals.append("transactional_entity_key")
    if many_files:
        signals.append(f"executemany({len(many_files)}_files)")
    if insert_files:
        signals.append(f"writes({len(insert_files)}_files)")
    return "fact", " + ".join(signals) if signals else "transactional_fact_default"


def build_in_memory_schema(
    prod_files: Sequence[str],
) -> Tuple[sqlite3.Connection, Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Strict SQLite 3.35.5 :memory: DB + full table/FK/index/CHECK/trigger introspection + data-driven tiering."""
    assert sqlite3.sqlite_version == "3.35.5", f"Required SQLite 3.35.5, got {sqlite3.sqlite_version}"
    conn = sqlite3.connect(":memory:")
    configure_connection(conn)

    for source in DDL_SOURCES:
        objs = source()
        for _name, ddl in objs.items():
            conn.executescript(ddl)

    seed_errors: List[str] = []
    for seed_fn in SEED_STATEMENT_SOURCES:
        sql = seed_fn()
        if sql and sql.strip():
            try:
                conn.executescript(sql)
            except sqlite3.Error as exc:
                seed_errors.append(f"{seed_fn.__name__}: {exc}")

    tables, schema_enums, triggers = introspect_schema(conn, prod_files)
    return conn, tables, schema_enums, triggers, seed_errors


def introspect_schema(
    conn: sqlite3.Connection,
    prod_files: Sequence[str],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Table/FK/index/CHECK/trigger introspection + data-driven tiering of an already-built schema connection
    (the live DDL in `build_in_memory_schema`, or a historical `schema.sql` loaded for baseline comparison)."""
    index_sql_map: Dict[str, str] = {}
    for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='index'").fetchall():
        index_sql_map[str(row[0])] = str(row[1] or "")

    raw_tables = [
        (str(r[0]), str(r[1] or ""))
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    known_tables = {t for t, _ in raw_tables}
    many_writes, insert_writes = _scan_table_write_evidence(prod_files, known_tables)

    tables: Dict[str, Dict[str, Any]] = {}
    schema_enums: List[Dict[str, Any]] = []
    fk_parents: Dict[str, Set[str]] = defaultdict(set)
    fk_children: Dict[str, Set[str]] = defaultdict(set)

    for tname, create_sql in raw_tables:
        is_without_rowid = bool(re.search(r"\bWITHOUT\s+ROWID\b", create_sql, re.IGNORECASE))
        raw_cols = [tuple(r) for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()]
        pk_entries = sorted([r for r in raw_cols if int(r[5]) > 0], key=lambda x: int(x[5]))
        pk_cols = [str(r[1]) for r in pk_entries]

        cols: Dict[str, Dict[str, Any]] = {}
        ordered_cols: List[str] = []
        for cid, cname, ctype, notnull, dflt, pk in raw_cols:
            ctype_s = str(ctype or "")
            pk_i = int(pk)
            raw_nn = bool(notnull)
            is_integer_pk = (len(pk_entries) == 1 and pk_i == 1 and ctype_s.strip().upper() == "INTEGER")
            eff_nn = raw_nn or is_integer_pk or (pk_i > 0 and is_without_rowid)
            cols[str(cname)] = {
                "cid": int(cid),
                "type": ctype_s,
                "notnull": eff_nn,
                "effective_notnull": eff_nn,
                "raw_notnull": raw_nn,
                "is_integer_pk": is_integer_pk,
                "default": dflt,
                "pk": pk_i > 0,
                "pk_ord": pk_i,
                "is_json": str(cname).lower().endswith("_json"),
            }
            ordered_cols.append(str(cname))

        indexes = []
        for idx_row in conn.execute(f'PRAGMA index_list("{tname}")').fetchall():
            _seq, idx_name, unique, origin, partial = tuple(idx_row)
            idx_cols = [str(r[2]) for r in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
            indexes.append({
                "name": str(idx_name),
                "unique": bool(unique),
                "origin": str(origin or ""),
                "partial": bool(partial),
                "cols": idx_cols,
                "sql": index_sql_map.get(str(idx_name), ""),
            })

        # Foreign keys grouped by FK id
        fk_groups: Dict[int, List[Tuple[Any, ...]]] = defaultdict(list)
        for fk_row in conn.execute(f'PRAGMA foreign_key_list("{tname}")').fetchall():
            fk_groups[int(fk_row[0])].append(tuple(fk_row))
        foreign_keys: List[Dict[str, Any]] = []
        for fid, rows in sorted(fk_groups.items()):
            rows.sort(key=lambda x: int(x[1]))
            ref_table = str(rows[0][2])
            from_cols = [str(r[3]) for r in rows]
            to_cols = [str(r[4]) if r[4] is not None else "" for r in rows]
            # If to_cols omitted in DDL, SQLite defaults to parent PK
            foreign_keys.append({
                "id": fid,
                "from_cols": from_cols,
                "ref_table": ref_table,
                "to_cols": to_cols,
                "on_update": str(rows[0][5] or "NO ACTION"),
                "on_delete": str(rows[0][6] or "NO ACTION"),
                "match": str(rows[0][7] or "NONE"),
            })
            fk_parents[tname].add(ref_table)
            fk_children[ref_table].add(tname)

        checks, table_enums = _extract_check_constraints(tname, create_sql, set(ordered_cols))
        schema_enums.extend(table_enums)

        is_singleton = common.is_singleton_table_ddl(pk_cols, create_sql)

        tables[tname] = {
            "name": tname,
            "tier": "",
            "tier_reason": "",
            "is_singleton": is_singleton,
            "is_without_rowid": is_without_rowid,
            "pk_cols": pk_cols,
            "columns": cols,
            "ordered_cols": ordered_cols,
            "col_count": len(ordered_cols),
            "notnull_cols": sorted(c for c, m in cols.items() if m["notnull"]),
            "json_cols": sorted(c for c, m in cols.items() if m["is_json"]),
            "indexes": indexes,
            "foreign_keys": foreign_keys,
            "check_constraints": checks,
            "executemany_files": many_writes.get(tname, []),
            "insert_files": insert_writes.get(tname, []),
            "create_sql": create_sql,
        }

    # Resolve omitted FK to_cols to parent PK and assign data-driven table tiers
    for tname, tmeta in tables.items():
        for fk in tmeta["foreign_keys"]:
            if not any(fk["to_cols"]) and fk["ref_table"] in tables:
                fk["to_cols"] = list(tables[fk["ref_table"]]["pk_cols"])
        tier, tier_reason = _classify_table_tier_data_driven(tname, tmeta, fk_parents, fk_children)
        tmeta["tier"] = tier
        tmeta["tier_reason"] = tier_reason
        # Drop verbose create_sql from final JSON metadata? Keep compact summary or remove create_sql before save
        del tmeta["create_sql"]

    # Extract ALL triggers
    triggers: List[Dict[str, Any]] = []
    for name, tbl_name, sql in conn.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall():
        triggers.append({
            "name": str(name),
            "table": str(tbl_name),
            "sql": str(sql or ""),
        })

    return tables, schema_enums, triggers


# ==============================================================================
# 3. Trigger Body EQP Regression Gate (`v5_trigger_eqp_regression`)
# ==============================================================================

def _column_sample_literal(tbl_meta: Optional[Dict[str, Any]], col_name: str) -> str:
    """Return SQL literal ('1' or "'x'") matching column affinity for NEW.<col>/OLD.<col>."""
    if tbl_meta is not None and col_name in tbl_meta["columns"]:
        ctype = tbl_meta["columns"][col_name]["type"].upper()
        if any(tok in ctype for tok in NUMERIC_TYPE_TOKENS):
            return "1"
        return "'x'"
    low = col_name.lower()
    if low in NUMERIC_COL_EXACT or low.endswith(NUMERIC_COL_SUFFIXES):
        return "1"
    return "'x'"


def _substitute_new_old(sql: str, tbl_meta: Optional[Dict[str, Any]]) -> str:
    """Replace NEW.<col> and OLD.<col> outside string literals with typed literals."""
    out: List[str] = []
    i = 0
    n = len(sql)
    new_old_re = re.compile(r'\b(?:NEW|OLD)\.(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))', re.IGNORECASE)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            j = n if nl == -1 else nl + 1
            out.append(sql[i:j])
            i = j
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            j = n if end == -1 else end + 2
            out.append(sql[i:j])
            i = j
            continue
        m = new_old_re.match(sql, i)
        if m:
            col = m.group(1) or m.group(2)
            out.append(_column_sample_literal(tbl_meta, col))
            i = m.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_trigger_parts(trigger_sql: str) -> Tuple[Optional[str], List[str]]:
    """Extract optional WHEN clause expression and list of SQL statements inside BEGIN ... END."""
    # Find BEGIN ... END respecting strings & comments
    # Locate the first top-level BEGIN keyword and the last END keyword
    i = 0
    n = len(trigger_sql)
    begin_start = -1
    begin_end = -1
    when_start = -1
    paren_depth = 0

    while i < n:
        ch = trigger_sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if trigger_sql[i] == "'":
                    if i + 1 < n and trigger_sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if trigger_sql[i] == '"':
                    if i + 1 < n and trigger_sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "-" and i + 1 < n and trigger_sql[i + 1] == "-":
            nl = trigger_sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and trigger_sql[i + 1] == "*":
            end = trigger_sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            i += 1
            continue
        if paren_depth == 0 and (ch.isalpha() or ch == "_"):
            j = i + 1
            while j < n and (trigger_sql[j].isalnum() or trigger_sql[j] == "_"):
                j += 1
            word = trigger_sql[i:j].upper()
            if word == "WHEN" and begin_start == -1 and when_start == -1:
                when_start = j
            elif word == "BEGIN" and begin_start == -1:
                begin_start = i
                begin_end = j
                break
            i = j
            continue
        i += 1

    if begin_start == -1:
        return None, []

    when_expr: Optional[str] = None
    if when_start != -1 and when_start < begin_start:
        when_expr = trigger_sql[when_start:begin_start].strip()

    # Trim trailing END [;]
    tail = trigger_sql[begin_end:].rstrip()
    tail = re.sub(r"\bEND\s*;?\s*$", "", tail, flags=re.IGNORECASE).strip()

    # Split statements on top-level ';' (outside quotes, comments, parens)
    stmts: List[str] = []
    cur: List[str] = []
    i = 0
    m_len = len(tail)
    pdepth = 0
    while i < m_len:
        ch = tail[i]
        if ch == "'":
            j = i + 1
            while j < m_len:
                if tail[j] == "'":
                    if j + 1 < m_len and tail[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            cur.append(tail[i:j])
            i = j
            continue
        if ch == '"':
            j = i + 1
            while j < m_len:
                if tail[j] == '"':
                    if j + 1 < m_len and tail[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            cur.append(tail[i:j])
            i = j
            continue
        if ch == "-" and i + 1 < m_len and tail[i + 1] == "-":
            nl = tail.find("\n", i + 2)
            j = m_len if nl == -1 else nl + 1
            cur.append(tail[i:j])
            i = j
            continue
        if ch == "/" and i + 1 < m_len and tail[i + 1] == "*":
            end = tail.find("*/", i + 2)
            j = m_len if end == -1 else end + 2
            cur.append(tail[i:j])
            i = j
            continue
        if ch == "(":
            pdepth += 1
            cur.append(ch)
            i += 1
            continue
        if ch == ")":
            pdepth = max(0, pdepth - 1)
            cur.append(ch)
            i += 1
            continue
        if ch == ";" and pdepth == 0:
            s = "".join(cur).strip()
            if s:
                stmts.append(s)
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    rem = "".join(cur).strip()
    if rem:
        stmts.append(rem)
    return when_expr, stmts


def _replace_raise_calls(sql: str) -> Tuple[str, bool]:
    """
    Handle RAISE(...) inside trigger statements so SQLite can EXPLAIN QUERY PLAN:
      - Pure `SELECT RAISE(...)` with no FROM/subquery -> returns (sql, True) (no I/O, pure abort).
      - `SELECT CASE WHEN EXISTS (...) THEN RAISE(...) END` -> replaces `RAISE(...)` with `1`, returns (patched, False).
    """
    up = _strip_sql_leading_comments(sql).upper()
    if "RAISE(" not in up and "RAISE (" not in up:
        return sql, False
    # Check if pure SELECT RAISE(...) without FROM or nested SELECT
    if re.match(r"^SELECT\s+RAISE\s*\([^)]*\)\s*$", up, re.DOTALL):
        return sql, True
    # Replace RAISE(...) expressions with literal 1 while respecting nested parens/quotes
    out: List[str] = []
    i = 0
    n = len(sql)
    raise_re = re.compile(r"\bRAISE\s*\(", re.IGNORECASE)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        m = raise_re.match(sql, i)
        if m:
            depth = 1
            j = m.end()
            in_s = False
            while j < n and depth > 0:
                c = sql[j]
                if c == "'":
                    if in_s and j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    in_s = not in_s
                elif not in_s:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            out.append("1")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out), False


def run_trigger_eqp_gate(
    conn: sqlite3.Connection,
    triggers: List[Dict[str, Any]],
    tables: Dict[str, Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Run EXPLAIN QUERY PLAN on every trigger body statement and WHEN subquery.
    Temporarily disables PRAGMA foreign_keys during trigger-body EQP because SQLite emits
    FkIfZero-guarded O(1) deferred-counter checks on plain `INSERT INTO parent` statements
    (actual missing FK child indexes are already reported zero-FP by `v5_fk_missing_child_index`).
    """
    known_tables = set(tables.keys())
    scan_re = re.compile(r"^SCAN\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)(?:\s+AS\s+([A-Za-z_][A-Za-z0-9_]*))?", re.IGNORECASE)
    search_re = re.compile(
        r"^SEARCH\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)(?:\s+AS\s+([A-Za-z_][A-Za-z0-9_]*))?\s+USING\s+(?:COVERING\s+)?INDEX\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)",
        re.IGNORECASE,
    )
    where_eq_col_re = re.compile(
        r"(?:([A-Za-z_][A-Za-z0-9_]*)\.)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s*=",
        re.IGNORECASE,
    )

    body_statements_total = 0
    body_statements_pure_raise_skipped = 0
    body_statements_eqp_run = 0
    when_subqueries_analyzed = 0
    statements_eqp_ok = 0
    statements_eqp_errors: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []

    prev_fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        def _extract_where_eq_cols(sql_text: str, alias_to_table: Dict[str, str], target_tbl: str) -> Set[str]:
            wm = re.search(r"\bWHERE\b(.*)$", sql_text, re.IGNORECASE | re.DOTALL)
            if not wm:
                return set()
            wtxt = wm.group(1)
            tbl_cols = set(tables[target_tbl]["ordered_cols"])
            tbl_aliases = {a for a, t in alias_to_table.items() if t == target_tbl}
            tbl_aliases.add(target_tbl)
            multi_table = len(set(alias_to_table.values())) > 1
            found: Set[str] = set()
            for m in where_eq_col_re.finditer(wtxt):
                qual_a, col = m.group(1), m.group(2)
                if col not in tbl_cols:
                    continue
                if qual_a is not None:
                    if qual_a in tbl_aliases:
                        found.add(col)
                elif not multi_table:
                    found.add(col)
            return found

        def _check_eqp(trig_name: str, trig_table: str, part_kind: str, sql_text: str) -> None:
            nonlocal statements_eqp_ok
            try:
                rows = conn.execute("EXPLAIN QUERY PLAN " + sql_text).fetchall()
            except sqlite3.Error as exc:
                statements_eqp_errors.append({
                    "trigger": trig_name,
                    "table": trig_table,
                    "part": part_kind,
                    "error": f"{type(exc).__name__}: {exc}",
                    "sql": " ".join(sql_text.split())[:200],
                })
                return
            statements_eqp_ok += 1
            plan_lines = [str(r[-1]) for r in rows]
            alias_to_table, _, _ = _parse_table_aliases_simple(sql_text, known_tables)
            for raw_line in plan_lines:
                line = raw_line.strip()
                up = line.upper()
                # Check 1: Unindexed SCAN TABLE on non-singleton table
                m = scan_re.match(line)
                if m:
                    ident = m.group(1)
                    if ident.upper() not in ("SUBQUERY", "CONSTANT") and "VIRTUAL TABLE" not in up and "USING " not in up:
                        tbl = ident if ident in known_tables else alias_to_table.get(ident)
                        if tbl and tbl in tables and not tables[tbl]["is_singleton"]:
                            findings.append({
                                "rule": "v5_trigger_eqp_regression",
                                "regression_kind": "unindexed_scan_table",
                                "severity": "high",
                                "motif": "G/N",
                                "trigger": trig_name,
                                "trigger_table": trig_table,
                                "part": part_kind,
                                "scanned_table": tbl,
                                "table_tier": tables[tbl]["tier"],
                                "eqp": plan_lines,
                                "sql": " ".join(sql_text.split())[:220],
                                "detail": f"触发器 {trig_name}（ON {trig_table}）在 {part_kind} 中对非单例表 {tbl}({tables[tbl]['tier']}) 触发无索引 SCAN TABLE",
                            })
                    continue

                # Check 2: Key-prefix index degradation (when a composite index is missing, SEARCH (disc=? AND key=?)
                # degrades to binding low-cardinality disc=? only; note idx_wb_plan_source_key(source_key) WHERE active = 1
                # is now a single-column partial unique index whose removal is caught by Check 1 SCAN TABLE above)
                sm = search_re.match(line)
                if sm:
                    ident = sm.group(1)
                    idx_name = sm.group(3)
                    used_expr = sm.group(4)
                    tbl = ident if ident in known_tables else alias_to_table.get(ident)
                    if not tbl or tbl not in tables or tables[tbl]["is_singleton"]:
                        continue
                    used_cols = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|>|<)", used_expr))
                    # Check if the chosen index is non-unique AND only binds a low-cardinality discriminator
                    # (e.g. kind/status/category/state/source) while WHERE also filters on a high-selectivity
                    # key column (*_key, *_ref, *_id, *_no, code) that is NOT bound in the index search!
                    where_eq_cols = _extract_where_eq_cols(sql_text, alias_to_table, tbl)
                    unbound_high_sel = sorted(
                        c for c in (where_eq_cols - used_cols)
                        if c == "id" or c.endswith(("_key", "_ref", "_id", "_no"))
                    )
                    low_card_only = bool(used_cols) and all(
                        c in ("kind", "status", "state", "category", "source", "scope", "day_type")
                        for c in used_cols
                    )
                    if low_card_only and unbound_high_sel:
                        findings.append({
                            "rule": "v5_trigger_eqp_regression",
                            "regression_kind": "index_prefix_degradation",
                            "severity": "high",
                            "motif": "G/N",
                            "trigger": trig_name,
                            "trigger_table": trig_table,
                            "part": part_kind,
                            "scanned_table": tbl,
                            "table_tier": tables[tbl]["tier"],
                            "index_used": idx_name,
                            "bound_index_cols": sorted(used_cols),
                            "unbound_key_cols": unbound_high_sel,
                            "eqp": plan_lines,
                            "sql": " ".join(sql_text.split())[:220],
                            "detail": (
                                f"触发器 {trig_name}（ON {trig_table}）在 {part_kind} 中对 {tbl} 仅按低基数前缀 "
                                f"{sorted(used_cols)} 走索引 {idx_name}，高选择性等值列 {unbound_high_sel} 未入索引前缀（复合索引前缀退化）"
                            ),
                        })

        for trig in triggers:
            tname = trig["name"]
            tbl_name = trig["table"]
            tbl_meta = tables.get(tbl_name)
            when_expr, stmts = _split_trigger_parts(trig["sql"])

            if when_expr and re.search(r"\bSELECT\b", when_expr, re.IGNORECASE):
                when_subqueries_analyzed += 1
                sub_when = _substitute_new_old(when_expr, tbl_meta)
                _check_eqp(tname, tbl_name, "WHEN", f"SELECT 1 WHERE {sub_when}")

            for idx, stmt in enumerate(stmts):
                body_statements_total += 1
                patched, is_pure_raise = _replace_raise_calls(stmt)
                if is_pure_raise:
                    # NEVER fold skipped pure-RAISE statements into statements_eqp_ok!
                    body_statements_pure_raise_skipped += 1
                    continue
                body_statements_eqp_run += 1
                sub_stmt = _substitute_new_old(patched, tbl_meta)
                _check_eqp(tname, tbl_name, f"BEGIN[{idx}]", sub_stmt)
    finally:
        conn.execute(f"PRAGMA foreign_keys = {'ON' if prev_fk else 'OFF'}")

    stats = {
        "triggers_analyzed": len(triggers),
        "statements_analyzed": body_statements_eqp_run + when_subqueries_analyzed,
        "body_statements_total": body_statements_total,
        "body_statements_eqp_run": body_statements_eqp_run,
        "body_statements_pure_raise_skipped": body_statements_pure_raise_skipped,
        "when_subqueries_analyzed": when_subqueries_analyzed,
        "statements_eqp_ok": statements_eqp_ok,
        "statements_eqp_error_count": len(statements_eqp_errors),
        "statements_eqp_errors": statements_eqp_errors[:20],
        "trigger_scan_findings": len(findings),
        "foreign_keys_pragma_during_probe": "OFF",
    }
    return stats, findings


# ==============================================================================
# 4. Schema CHECK Enum vs Code Literal Set Gate (`v5_schema_check_enum_mismatch`)
# ==============================================================================

_ENUM_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,40}$")
_UI_FILTER_SENTINELS = frozenset({"all"})


def _extract_py_string_collections(rel_path: str, tree: ast.Module, lines: List[str]) -> List[Dict[str, Any]]:
    """Extract string-literal sets/tuples/lists/frozensets (len >= 2) from a Python module."""
    out: List[Dict[str, Any]] = []
    seen_spans: Set[Tuple[int, int]] = set()

    def _is_str_literal_list(elts: List[ast.expr]) -> Optional[List[str]]:
        if len(elts) < 2 or len(elts) > 24:
            return None
        vals: List[str] = []
        for e in elts:
            if isinstance(e, ast.Constant) and isinstance(e.value, str) and _ENUM_TOKEN_RE.match(e.value):
                vals.append(e.value)
            else:
                return None
        # Deduplicate while preserving order
        uniq = list(dict.fromkeys(vals))
        return uniq if len(uniq) >= 2 else None

    for node in ast.walk(tree):
        # Skip dict keys/values that are table column definitions or field lists? We filter conservatively below.
        vals: Optional[List[str]] = None
        target_node = node
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            # Skip if direct child of frozenset(...) / set(...) so we don't double-report
            parent = getattr(node, "_parent", None)
            if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id in ("frozenset", "set"):
                continue
            # Skip if inside a Dict key/value that is clearly a field-name projection or schema declaration
            vals = _is_str_literal_list(node.elts)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("frozenset", "set")
            and len(node.args) == 1
            and isinstance(node.args[0], (ast.Tuple, ast.List, ast.Set))
        ):
            vals = _is_str_literal_list(node.args[0].elts)

        if vals is not None:
            key = (target_node.lineno, target_node.col_offset)
            if key in seen_spans:
                continue
            seen_spans.add(key)
            p = getattr(target_node, "_parent", None)
            # Exclude dict key-set comparisons (`{"run_ref", "candidate_ref", "plan_ref"} <= set(context)`)
            if isinstance(p, ast.Compare) and any(isinstance(op, (ast.LtE, ast.Lt, ast.GtE, ast.Gt)) for op in p.ops):
                if all(v.endswith(("_ref", "_id", "_key", "_at", "_us")) for v in vals):
                    continue
            # Exclude write-context capability action lists (`issue_context(ref, ["supplement", "correct", "report_void"])`)
            if isinstance(p, ast.Call):
                call_name = ""
                if isinstance(p.func, ast.Name):
                    call_name = p.func.id
                elif isinstance(p.func, ast.Attribute):
                    call_name = p.func.attr
                if call_name in ("issue_context", "issue_write_context", "keys_conform", "_object"):
                    continue
            assign_name = ""
            if isinstance(p, ast.Assign) and len(p.targets) == 1 and isinstance(p.targets[0], ast.Name):
                assign_name = p.targets[0].id
            elif isinstance(p, ast.AnnAssign) and isinstance(p.target, ast.Name):
                assign_name = p.target.id
            out.append({
                "path": rel_path,
                "line": target_node.lineno,
                "symbol": common.enclosing_qualname(target_node),
                "var_name": assign_name,
                "values": vals,
                "snippet": common.snippet_at(lines, target_node.lineno),
            })
    return out


def _extract_js_string_collections(rel_path: str) -> List[Dict[str, Any]]:
    """Extract string-literal arrays/Sets (len >= 2) from frontend JS/JSX files."""
    src = common.read_source(rel_path)
    lines = src.splitlines()
    # Strip block comments and line comments preserving line numbers
    def _blank_comments(m: re.Match) -> str:
        return "\n" * m.group(0).count("\n")

    clean = re.sub(r"/\*.*?\*/", _blank_comments, src, flags=re.DOTALL)
    clean = re.sub(r"(^|[^:\\])//[^\n]*", lambda m: m.group(1), clean)

    arr_re = re.compile(
        r"(?:new\s+Set\s*\(\s*)?\[\s*((?:['\"][a-z][a-z0-9_-]{0,40}['\"]\s*,\s*)+['\"][a-z][a-z0-9_-]{0,40}['\"]\s*,?)\s*\]"
    )
    str_re = re.compile(r"['\"]([a-z][a-z0-9_-]{0,40})['\"]")

    out: List[Dict[str, Any]] = []
    for m in arr_re.finditer(clean):
        # Skip JSX UI render loops (`['delivery', 'pressure', ...].map(...)`)
        after = clean[m.end():m.end() + 40].lstrip()
        if rel_path.endswith(".jsx") and after.startswith(".map("):
            continue
        # Skip HTTP API command-action whitelists (`kind !== 'execution' || !['create', ...].includes(action)`)
        before = clean[max(0, m.start() - 100):m.start()]
        if "kind" in before and "action" in after:
            continue
        vals = list(dict.fromkeys(str_re.findall(m.group(1))))
        if len(vals) < 2 or len(vals) > 24:
            continue
        lineno = clean[:m.start()].count("\n") + 1
        out.append({
            "path": rel_path,
            "line": lineno,
            "symbol": "<js>",
            "var_name": "",
            "values": vals,
            "snippet": common.snippet_at(lines, lineno),
        })
    return out


def run_schema_check_enum_gate(
    schema_enums: List[Dict[str, Any]],
    prod_files: Sequence[str],
    js_files: Sequence[str],
    changed: Set[str],
    parsed_py_cache: Dict[str, Tuple[ast.Module, List[str]]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Compare all SQLite CHECK(...) string enums against production Python & frontend JS/JSX literal sets."""
    # Precompute union sets per column name and cross-status unions (public status = status + inactive_reason)
    all_enum_sets: List[Tuple[Dict[str, Any], Set[str]]] = [
        (e, set(e["allowed_values"])) for e in schema_enums
    ]
    # Also compute union of all allowed values for the same column name across tables
    # (e.g., `status` across Machines/Operators/Suppliers/MachineDowntimes, `source` across BatchOperations/WorkbenchProductionReports)
    by_col_name_union: Dict[str, Set[str]] = defaultdict(set)
    for e, s in all_enum_sets:
        by_col_name_union[e["column"]].update(s)

    # Known legitimate composite domain unions in schema: e.g. public resource status combines `status` + `inactive_reason`
    composite_status_union: Set[str] = set()
    for e, s in all_enum_sets:
        if e["column"] in ("status", "inactive_reason") and e["table"] in (
            "Machines", "Operators", "Suppliers", "Materials",
            "WorkbenchMachineGroups", "WorkbenchShiftProfiles",
            "WorkbenchOperatorProfiles", "WorkbenchSupplierProfiles",
        ):
            composite_status_union.update(s)

    # Also build set of all real DB column names so column-list tuples like ("priority", "ready_status") or ("source", "status") are never mistaken for enum values!
    # Wait: only exclude if a literal set looks like a DB column/field name list AND not enum values.
    # Actually we check overlap >= 2 with `allowed_values` (values like 'complete', 'partial', 'active', 'internal', NOT column names!).
    # One subtle edge case: column names like ('source', 'status') won't overlap with enum values ('internal', 'external').
    # However, ('material', 'actual', 'external', 'delivery', 'downtime') IS WorkbenchDashboardItems.category!
    # And ('material', 'machine', 'operator', 'supplier', 'op_type') is resource table kinds (only 1 overlap with dashboard category).

    candidates: List[Dict[str, Any]] = []
    for rel in prod_files:
        # Skip schema DDL definition modules themselves? No, they are SQL strings, not Python literal tuples.
        tree, lines = parsed_py_cache[rel]
        candidates.extend(_extract_py_string_collections(rel, tree, lines))
    for rel in js_files:
        candidates.extend(_extract_js_string_collections(rel))

    hits: List[Dict[str, Any]] = []
    ui_all_filtered = 0
    subset_valid_count = 0
    composite_union_filtered = 0
    cross_domain_skipped = 0

    # Generic shared vocabulary that appears in non-enum contexts (e.g. boolean yes/no, or single generic words)
    # Require either:
    #   - overlap >= 2 with a schema enum where overlap / len(allowed) >= 0.5 OR overlap >= 3
    #   - AND extra values are NOT purely another valid schema enum's values when combining two distinct domain kinds
    # Wait: let's inspect carefully!
    for cand in candidates:
        cset = set(cand["values"])
        # 1. Exact subset of ANY schema enum -> 100% valid
        if any(cset <= eset for _, eset in all_enum_sets):
            subset_valid_count += 1
            continue

        # 2. UI filter sentinel ('all', ...) where removing 'all' is a valid subset of a schema enum
        if _UI_FILTER_SENTINELS & cset:
            stripped = cset - _UI_FILTER_SENTINELS
            if len(stripped) >= 2 and any(stripped <= eset for _, eset in all_enum_sets):
                ui_all_filtered += 1
                continue
            if len(stripped) >= 2 and stripped <= composite_status_union and any(
                len(stripped & eset) >= 2 for e, eset in all_enum_sets if e["column"] in ("status", "inactive_reason")
            ):
                ui_all_filtered += 1
                continue

        # 3. Composite public resource status union (Machines/Operators/Suppliers status + inactive_reason)
        if cset <= composite_status_union:
            composite_union_filtered += 1
            continue

        # 4. Find best matching schema enum with overlap >= 2
        best: Optional[Tuple[Tuple[int, float, int], Dict[str, Any], Set[str], Set[str]]] = None
        for e, eset in all_enum_sets:
            overlap = cset & eset
            if len(overlap) < 2:
                continue
            extra = cset - eset
            if not extra:
                continue
            # Rank: more overlap first, higher Jaccard, fewer extra values, prefer larger enum domain
            jaccard = len(overlap) / float(len(cset | eset))
            score = (len(overlap), round(jaccard, 4), -len(extra))
            if best is None or score > best[0]:
                best = (score, e, overlap, extra)

        if best is None:
            continue

        _score, best_enum, overlap, extra = best
        # Precision guard: require high structural alignment (Jaccard >= 0.65 and majority overlap),
        # preventing unrelated vocabularies that merely share 2 generic words (like 'complete','partial'
        # in execution status vs run receipt state) from producing false positives!
        jaccard = len(overlap) / float(len(cset | set(best_enum["allowed_values"])))
        overlap_ratio_code = len(overlap) / float(len(cset))
        overlap_ratio_enum = len(overlap) / float(len(best_enum["allowed_values"]))
        if jaccard < 0.65 or overlap_ratio_code < 0.65 or overlap_ratio_enum < 0.65:
            cross_domain_skipped += 1
            continue

        # Also skip UI filter superset lists that include `'all'` AND an official-timeline/UI state alongside a full DB enum
        if "all" in cset and (cset - {"all"}) > set(best_enum["allowed_values"]):
            ui_all_filtered += 1
            continue

        # Exclude if `cset` is a subset of same-column union across tables
        if cset <= by_col_name_union.get(best_enum["column"], set()):
            composite_union_filtered += 1
            continue

        hits.append({
            "rule": "v5_schema_check_enum_mismatch",
            "status": "retired_informational",
            "gate_eligible": False,
            "severity": "informational",
            "motif": "A/J",
            "path": cand["path"],
            "line": cand["line"],
            "symbol": cand["symbol"],
            "var_name": cand["var_name"],
            "bucket": common.bucket_of(cand["path"], changed),
            "table": best_enum["table"],
            "column": best_enum["column"],
            "allowed_values": best_enum["allowed_values"],
            "code_values": sorted(cset),
            "overlap_values": sorted(overlap),
            "extra_values": sorted(extra),
            "snippet": cand["snippet"],
            "detail": (
                f"[RETIRED/INFORMATIONAL] 代码常量集 {sorted(cset)} 与 {best_enum['table']}.{best_enum['column']} 的 CHECK 枚举 "
                f"{best_enum['allowed_values']} 重叠 {len(overlap)} 项，含 Schema 不存在的取值 {sorted(extra)}（通用跨领域集合相似度已退役，不作门禁）"
            ),
        })

    stats = {
        "status": "retired_informational",
        "gate_eligible": False,
        "retired_reason": "Cross-domain set similarity can both miss invalid values (e.g. queued masked by Jobs) and false-positive across domains.",
        "schema_enums_count": len(schema_enums),
        "code_literal_sets_scanned": len(candidates),
        "subset_valid_count": subset_valid_count,
        "ui_all_filtered": ui_all_filtered,
        "composite_union_filtered": composite_union_filtered,
        "cross_domain_skipped": cross_domain_skipped,
        "mismatch_hits": len(hits),
        "informational_hits": hits,
    }
    return stats, hits


# ==============================================================================
# 5. Safe Pure SQL Resolver & Finite Concrete Variant Evaluator (V5 Upgraded)
# ==============================================================================

class _DynToken:
    def __init__(self, hint: str = "dyn") -> None:
        self.hint = hint

    def __repr__(self) -> str:
        return f"_DynToken({self.hint!r})"


DYN_UNKNOWN = _DynToken("dyn")


def _is_pure_value(val: Any) -> bool:
    if isinstance(val, (str, int, float, bool)) or val is None:
        return True
    if isinstance(val, enum.Enum):
        return True
    if isinstance(val, (tuple, list, frozenset, set)):
        return len(val) <= 64 and all(isinstance(x, (str, int, float, bool)) or x is None for x in val)
    if isinstance(val, dict):
        return len(val) <= 64 and all(
            isinstance(k, (str, int)) and (isinstance(v, (str, int, float, bool)) or v is None or isinstance(v, (tuple, list, frozenset)))
            for k, v in val.items()
        )
    return False


_IMPORTED_MODULES_CACHE: Dict[str, Any] = {}
_PARSED_MODULE_AST_CACHE: Dict[str, Tuple[ast.Module, List[str]]] = {}
_TABLE_COLUMNS_MAP: Optional[Dict[str, Any]] = None
_SQL_RANKS_ORDER_BY: Optional[Any] = None


def _ensure_order_by_helpers() -> None:
    global _TABLE_COLUMNS_MAP, _SQL_RANKS_ORDER_BY
    if _TABLE_COLUMNS_MAP is not None:
        return
    try:
        tc_mod = importlib.import_module("core.services.workbench.facts.table_columns")
        sr_mod = importlib.import_module("data.repositories.sql_ranks")
        _TABLE_COLUMNS_MAP = getattr(tc_mod, "_COLUMNS", {})
        _SQL_RANKS_ORDER_BY = getattr(sr_mod, "order_by", None)
    except Exception:
        _TABLE_COLUMNS_MAP = {}
        _SQL_RANKS_ORDER_BY = None


def _infer_table_column_kind_from_code(code_expr: str, rel_path: str) -> Optional[str]:
    low = code_expr.lower()
    if "material_id" in low or "material_query_repo" in rel_path:
        return "material"
    if "machine_id" in low:
        return "machine"
    if "operator_id" in low:
        return "operator"
    if "supplier_id" in low:
        return "supplier"
    if "op_type_id" in low:
        return "op_type"
    if "group_id" in low:
        return "machine_group"
    if "profile_id" in low:
        return "shift_profile"
    return None


def _load_module_runtime(rel_path: str) -> Optional[Any]:
    if rel_path in _IMPORTED_MODULES_CACHE:
        return _IMPORTED_MODULES_CACHE[rel_path]
    if not (
        rel_path.startswith("data/")
        or rel_path.startswith("core/models/")
        or rel_path.startswith("core/infrastructure/")
    ):
        _IMPORTED_MODULES_CACHE[rel_path] = None
        return None
    mod_name = rel_path[:-3].replace("/", ".")
    if mod_name.endswith(".__init__"):
        mod_name = mod_name[:-9]
    try:
        mod = importlib.import_module(mod_name)
    except Exception:
        mod = None
    _IMPORTED_MODULES_CACHE[rel_path] = mod
    return mod


def _get_module_ast(rel_path: str) -> Optional[ast.Module]:
    if rel_path not in _PARSED_MODULE_AST_CACHE:
        full = os.path.join(REPO_ROOT, rel_path)
        if not os.path.isfile(full):
            return None
        _PARSED_MODULE_AST_CACHE[rel_path] = common.parse_with_parents(rel_path)
    return _PARSED_MODULE_AST_CACHE[rel_path][0]


def _resolve_imported_rel_path(current_rel: str, module: Optional[str], level: int) -> Optional[str]:
    if level > 0:
        cur_dir = os.path.dirname(current_rel)
        for _ in range(level - 1):
            cur_dir = os.path.dirname(cur_dir)
        base = cur_dir
        if module:
            cand = os.path.join(base, *module.split(".")) + ".py"
        else:
            cand = os.path.join(base, "__init__.py")
    else:
        if not module:
            return None
        cand = os.path.join(*module.split(".")) + ".py"
    cand = cand.replace("\\", "/")
    if os.path.isfile(os.path.join(REPO_ROOT, cand)):
        return cand
    pkg_init = cand[:-3] + "/__init__.py"
    if os.path.isfile(os.path.join(REPO_ROOT, pkg_init)):
        return pkg_init
    return None


def _dedup_variants(items: List[Tuple[Any, str]], limit: int = MAX_INTERNAL_VARIANTS) -> List[Tuple[Any, str]]:
    out: List[Tuple[Any, str]] = []
    seen: Set[str] = set()
    for val, cond in items:
        try:
            key = repr(val)
        except Exception:
            key = str(id(val))
        if key not in seen:
            seen.add(key)
            out.append((val, cond))
            if len(out) >= limit:
                break
    return out


def _conds_compatible(c1: str, c2: str) -> bool:
    """Prune impossible cross-product branch combinations (conflicting key=... or if(X) vs else(X))."""
    if not c1 or not c2 or c1 == "base" or c2 == "base":
        return True
    # 1. Conflicting key='...' bindings
    m1 = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)=('[^']*')", c1)
    if m1:
        d1 = dict(m1)
        for k, v in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)=('[^']*')", c2):
            if k in d1 and d1[k] != v:
                return False
    # 2. Conflicting if(X) vs else(X)
    ifs1 = set(re.findall(r"\bif\(([^)]+)\)", c1))
    elses1 = set(re.findall(r"\belse\(([^)]+)\)", c1))
    ifs2 = set(re.findall(r"\bif\(([^)]+)\)", c2))
    elses2 = set(re.findall(r"\belse\(([^)]+)\)", c2))
    if (ifs1 & elses2) or (elses1 & ifs2):
        return False
    return True


def _combine_conds(c1: str, c2: str) -> str:
    if not c1 or c1 == "base":
        return c2 or "base"
    if not c2 or c2 == "base":
        return c1
    if c2 in c1:
        return c1
    if c1 in c2:
        return c2
    return f"{c1} && {c2}"


def _is_placeholder_gen_or_mult(node: ast.AST) -> bool:
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        if isinstance(node.elt, ast.Constant) and node.elt.value == "?":
            return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        for side in (node.left, node.right):
            if isinstance(side, (ast.List, ast.Tuple)) and len(side.elts) == 1:
                if isinstance(side.elts[0], ast.Constant) and side.elts[0].value == "?":
                    return True
    return False


def _is_pure_sql_builder_ast(fn_node: ast.AST) -> bool:
    if not isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            if sub.func.attr in SQL_CALL_METHODS or sub.func.attr in ("commit", "rollback", "open", "write"):
                return False
    return True


class ModuleContext:
    def __init__(self, rel_path: str, tree: ast.Module) -> None:
        self.rel_path = rel_path
        self.tree = tree
        self.runtime_mod = _load_module_runtime(rel_path)
        self.constants: Dict[str, Any] = {}
        self.functions: Dict[str, ast.FunctionDef] = {}
        self.classes: Dict[str, ast.ClassDef] = {}
        self.imported_funcs: Dict[str, Tuple[str, ast.FunctionDef]] = {}
        self.runtime_callables: Dict[str, Any] = {}
        self._build()

    def _build(self) -> None:
        if self.runtime_mod is not None:
            for name, val in vars(self.runtime_mod).items():
                if _is_pure_value(val):
                    self.constants[name] = val
                elif isinstance(val, type) and issubclass(val, enum.Enum):
                    self.constants[name] = val
                elif callable(val) and not isinstance(val, type):
                    mod_of = getattr(val, "__module__", "") or ""
                    if mod_of.startswith(("data.", "core.models.", "core.infrastructure.", "core.shared.")):
                        self.runtime_callables[name] = val

        for stmt in self.tree.body:
            if isinstance(stmt, ast.FunctionDef):
                self.functions[stmt.name] = stmt
            elif isinstance(stmt, ast.ClassDef):
                self.classes[stmt.name] = stmt
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                tname = stmt.targets[0].id
                if tname not in self.constants:
                    val = self._eval_simple_const(stmt.value)
                    if val is not None:
                        self.constants[tname] = val
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                tname = stmt.target.id
                if tname not in self.constants:
                    val = self._eval_simple_const(stmt.value)
                    if val is not None:
                        self.constants[tname] = val
            elif isinstance(stmt, ast.ImportFrom):
                target_rel = _resolve_imported_rel_path(self.rel_path, stmt.module, stmt.level)
                if target_rel:
                    target_tree = _get_module_ast(target_rel)
                    target_mod = _load_module_runtime(target_rel)
                    if target_tree is not None:
                        target_fns = {s.name: s for s in target_tree.body if isinstance(s, ast.FunctionDef)}
                        for alias in stmt.names:
                            local_name = alias.asname or alias.name
                            if alias.name in target_fns:
                                self.imported_funcs[local_name] = (target_rel, target_fns[alias.name])
                            if target_mod is not None and hasattr(target_mod, alias.name):
                                attr = getattr(target_mod, alias.name)
                                if _is_pure_value(attr) and local_name not in self.constants:
                                    self.constants[local_name] = attr
                                elif callable(attr) and not isinstance(attr, type) and local_name not in self.runtime_callables:
                                    self.runtime_callables[local_name] = attr

    def _eval_simple_const(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in self.constants:
            return self.constants[node.id]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left_val = self._eval_simple_const(node.left)
            right_val = self._eval_simple_const(node.right)
            if isinstance(left_val, str) and isinstance(right_val, str):
                return left_val + right_val
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            items = [self._eval_simple_const(e) for e in node.elts]
            if all(x is not None for x in items):
                return tuple(items)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "frozenset" and len(node.args) == 1:
            inner = self._eval_simple_const(node.args[0])
            if isinstance(inner, tuple):
                return frozenset(inner)
        return None


class VariantEvaluator:
    """Statement-order finite-variant SQL evaluator (NEVER fabricates WHERE 1=1 or ORDER BY 1)."""

    def __init__(self, mod_ctx: ModuleContext, class_node: Optional[ast.ClassDef] = None) -> None:
        self.mod_ctx = mod_ctx
        self.class_node = class_node
        self.class_methods: Dict[str, ast.FunctionDef] = {}
        self.class_consts: Dict[str, Any] = {}
        self.runtime_cls: Optional[type] = None
        if class_node is not None:
            for stmt in class_node.body:
                if isinstance(stmt, ast.FunctionDef):
                    self.class_methods[stmt.name] = stmt
                elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    v = mod_ctx._eval_simple_const(stmt.value)
                    if v is not None:
                        self.class_consts[stmt.targets[0].id] = v
            if mod_ctx.runtime_mod is not None and hasattr(mod_ctx.runtime_mod, class_node.name):
                cls_obj = getattr(mod_ctx.runtime_mod, class_node.name)
                if isinstance(cls_obj, type):
                    self.runtime_cls = cls_obj
                    for k, v in vars(cls_obj).items():
                        if _is_pure_value(v):
                            self.class_consts[k] = v

    def initial_env(self) -> Dict[str, List[Tuple[Any, str]]]:
        env: Dict[str, List[Tuple[Any, str]]] = {}
        for k, v in self.mod_ctx.constants.items():
            env[k] = [(v, "base")]
        return env

    def _eval_helper_return_variants(
        self,
        fn_node: ast.FunctionDef,
        arg_vals: List[List[Tuple[Any, str]]],
        kw_vals: Dict[str, List[Tuple[Any, str]]],
        helper_mod_ctx: ModuleContext,
        helper_class_node: Optional[ast.ClassDef] = None,
        depth: int = 0,
    ) -> Optional[List[Tuple[Any, str]]]:
        if depth > 4 or not _is_pure_sql_builder_ast(fn_node):
            return None
        sub_eval = VariantEvaluator(helper_mod_ctx, helper_class_node)
        sub_env = sub_eval.initial_env()
        params = [a.arg for a in fn_node.args.args]
        if params and params[0] in ("self", "cls"):
            params = params[1:]
        for pname, pvals in zip(params, arg_vals):
            sub_env[pname] = pvals
        for k, kvals in kw_vals.items():
            sub_env[k] = kvals
        returns: List[Tuple[Any, str]] = []
        sub_eval._walk_stmts_collect_returns(fn_node.body, sub_env, returns, depth + 1, cond_prefix=fn_node.name)
        return _dedup_variants(returns) if returns else None

    def _walk_stmts_collect_returns(
        self,
        stmts: List[ast.stmt],
        env: Dict[str, List[Tuple[Any, str]]],
        returns: List[Tuple[Any, str]],
        depth: int,
        cond_prefix: str = "",
    ) -> Dict[str, List[Tuple[Any, str]]]:
        cur_env = {k: list(v) for k, v in env.items()}
        for stmt in stmts:
            if isinstance(stmt, ast.Return) and stmt.value is not None:
                vals = self.eval_expr(stmt.value, cur_env, depth)
                for v, c in vals:
                    returns.append((v, _combine_conds(cond_prefix, c)))
            elif isinstance(stmt, ast.If):
                c_txt = self._short_cond(stmt.test)
                env_then = self._walk_stmts_collect_returns(
                    stmt.body, copy.deepcopy(cur_env), returns, depth,
                    _combine_conds(cond_prefix, f"if({c_txt})"),
                )
                if stmt.orelse:
                    env_else = self._walk_stmts_collect_returns(
                        stmt.orelse, copy.deepcopy(cur_env), returns, depth,
                        _combine_conds(cond_prefix, f"else({c_txt})"),
                    )
                else:
                    env_else = cur_env
                cur_env = self._merge_envs(env_then, env_else)
            else:
                cur_env = self.exec_stmt(stmt, cur_env, depth)
        return cur_env

    def _short_cond(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name):
            op = type(node.ops[0]).__name__ if node.ops else ""
            return f"{node.left.id}:{op}"
        if isinstance(node, ast.Attribute):
            return node.attr
        return type(node).__name__

    def _merge_envs(
        self,
        e1: Dict[str, List[Tuple[Any, str]]],
        e2: Dict[str, List[Tuple[Any, str]]],
    ) -> Dict[str, List[Tuple[Any, str]]]:
        keys = set(e1.keys()) | set(e2.keys())
        out: Dict[str, List[Tuple[Any, str]]] = {}
        for k in keys:
            merged: List[Tuple[Any, str]] = []
            if k in e1:
                merged.extend(e1[k])
            if k in e2:
                merged.extend(e2[k])
            out[k] = _dedup_variants(merged)
        return out

    def exec_stmt(
        self,
        stmt: ast.stmt,
        env: Dict[str, List[Tuple[Any, str]]],
        depth: int = 0,
    ) -> Dict[str, List[Tuple[Any, str]]]:
        if isinstance(stmt, ast.Assign):
            vals = self.eval_expr(stmt.value, env, depth)
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    env[tgt.id] = _dedup_variants(vals)
                elif isinstance(tgt, (ast.Tuple, ast.List)):
                    for idx, elt in enumerate(tgt.elts):
                        if isinstance(elt, ast.Name):
                            extracted: List[Tuple[Any, str]] = []
                            for v, c in vals:
                                if isinstance(v, (tuple, list)) and idx < len(v):
                                    extracted.append((v[idx], c))
                            if extracted:
                                env[elt.id] = _dedup_variants(extracted)
            return env

        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            env[stmt.target.id] = _dedup_variants(self.eval_expr(stmt.value, env, depth))
            return env

        if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add):
            lhs_vals = env.get(stmt.target.id, [(DYN_UNKNOWN, "base")])
            rhs_vals = self.eval_expr(stmt.value, env, depth)
            combined: List[Tuple[Any, str]] = []
            for lv, lc in lhs_vals:
                for rv, rc in rhs_vals:
                    if not _conds_compatible(lc, rc):
                        continue
                    cc = _combine_conds(lc, rc)
                    if isinstance(lv, str) and isinstance(rv, str):
                        combined.append((lv + rv, cc))
                    elif isinstance(lv, list) and isinstance(rv, list):
                        combined.append((lv + rv, cc))
                    else:
                        combined.append((self._to_str(lv) + self._to_str(rv), cc))
            env[stmt.target.id] = _dedup_variants(combined)
            return env

        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.attr in ("append", "extend")
                and len(call.args) == 1
            ):
                vname = call.func.value.id
                if vname in env:
                    arg_vals = self.eval_expr(call.args[0], env, depth)
                    new_lists: List[Tuple[Any, str]] = []
                    for lv, lc in env[vname]:
                        if not isinstance(lv, list):
                            new_lists.append((lv, lc))
                            continue
                        for av, ac in arg_vals:
                            if not _conds_compatible(lc, ac):
                                continue
                            cc = _combine_conds(lc, ac)
                            if call.func.attr == "append":
                                new_lists.append((lv + [self._to_str(av)], cc))
                            elif isinstance(av, (list, tuple)):
                                new_lists.append((lv + [self._to_str(x) for x in av], cc))
                            else:
                                new_lists.append((lv + ["__DYN__"], cc))
                    env[vname] = _dedup_variants(new_lists)
            return env

        if isinstance(stmt, ast.If):
            narrow_var, narrow_vals = self._detect_membership_guard(stmt, env)
            if narrow_var is not None and narrow_vals:
                env[narrow_var] = narrow_vals
                return env

            c_txt = self._short_cond(stmt.test)
            env_then = copy.deepcopy(env)
            for s in stmt.body:
                env_then = self.exec_stmt(s, env_then, depth)
            for k, vlist in env_then.items():
                if k not in env or env_then[k] != env[k]:
                    env_then[k] = [(v, _combine_conds(c, f"if({c_txt})")) for v, c in vlist]

            env_else = copy.deepcopy(env)
            if stmt.orelse:
                for s in stmt.orelse:
                    env_else = self.exec_stmt(s, env_else, depth)
                for k, vlist in env_else.items():
                    if k not in env or env_else[k] != env[k]:
                        env_else[k] = [(v, _combine_conds(c, f"else({c_txt})")) for v, c in vlist]
            return self._merge_envs(env_then, env_else)

        return env

    def _detect_membership_guard(
        self, stmt: ast.If, env: Dict[str, List[Tuple[Any, str]]]
    ) -> Tuple[Optional[str], List[Tuple[Any, str]]]:
        if not stmt.body or not isinstance(stmt.body[-1], (ast.Raise, ast.Return)):
            return None, []
        test = stmt.test
        if (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotIn)
            and isinstance(test.left, ast.Name)
            and len(test.comparators) == 1
        ):
            comp_vals = self.eval_expr(test.comparators[0], env, 0)
            out: List[Tuple[Any, str]] = []
            for cv, _ in comp_vals:
                if isinstance(cv, (frozenset, set, tuple, list)):
                    for item in sorted(str(x) for x in cv if isinstance(x, str)):
                        out.append((item, f"{test.left.id}={item!r}"))
            if out:
                return test.left.id, out[:MAX_INTERNAL_VARIANTS]
        return None, []

    def _to_str(self, val: Any) -> str:
        if isinstance(val, _DynToken):
            return "__DYN__"
        if isinstance(val, str):
            return val
        if isinstance(val, enum.Enum):
            return str(val.value)
        if isinstance(val, (int, float, bool)):
            return str(val)
        return "__DYN__"

    def eval_expr(
        self,
        node: ast.AST,
        env: Dict[str, List[Tuple[Any, str]]],
        depth: int = 0,
    ) -> List[Tuple[Any, str]]:
        if depth > 7:
            return [(DYN_UNKNOWN, "base")]

        if isinstance(node, ast.Constant):
            return [(node.value, "base")]

        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            return [(DYN_UNKNOWN, "base")]

        if isinstance(node, ast.List):
            if not node.elts:
                return [([], "base")]
            acc: List[Tuple[List[Any], str]] = [([], "base")]
            for elt in node.elts:
                ev = self.eval_expr(elt, env, depth + 1)
                nxt: List[Tuple[List[Any], str]] = []
                for lst, lc in acc:
                    for v, vc in ev:
                        if not _conds_compatible(lc, vc):
                            continue
                        nxt.append((lst + [v], _combine_conds(lc, vc)))
                        if len(nxt) >= MAX_INTERNAL_VARIANTS:
                            break
                    if len(nxt) >= MAX_INTERNAL_VARIANTS:
                        break
                acc = nxt
            return [(lst, c) for lst, c in acc]

        if isinstance(node, ast.ListComp) and len(node.generators) == 1:
            # Handle list comprehension of SQL clause builders like
            # `[_part_order_clause(item["field"], "DESC" if ... else "ASC") for item in ordering]`
            gen = node.generators[0]
            iter_vals = self.eval_expr(gen.iter, env, depth + 1)
            # Case A: concrete iterable
            concrete_lists: List[Tuple[List[Any], str]] = []
            for iv, ic in iter_vals:
                if isinstance(iv, (tuple, list, frozenset, set)) and len(iv) > 0 and isinstance(gen.target, ast.Name):
                    elems: List[Any] = []
                    ok = True
                    for item in iv:
                        sub_env = dict(env)
                        sub_env[gen.target.id] = [(item, "base")]
                        ev = self.eval_expr(node.elt, sub_env, depth + 1)
                        if ev and not isinstance(ev[0][0], _DynToken):
                            elems.append(ev[0][0])
                        else:
                            ok = False
                            break
                    if ok:
                        concrete_lists.append((elems, ic))
            if concrete_lists:
                return _dedup_variants(concrete_lists)
            # Case B: dynamic iterable whose element expression evaluates to finite concrete SQL strings
            elt_vals = self.eval_expr(node.elt, env, depth + 1)
            finite_clauses: List[Tuple[List[str], str]] = []
            for ev, ec in elt_vals:
                if isinstance(ev, str) and "__DYN__" not in ev and ev.strip():
                    finite_clauses.append(([ev], ec))
            if finite_clauses:
                return _dedup_variants(finite_clauses)
            return [(DYN_UNKNOWN, "base")]

        if isinstance(node, ast.Tuple):
            if not node.elts:
                return [((), "base")]
            acc_t: List[Tuple[Tuple[Any, ...], str]] = [((), "base")]
            for elt in node.elts:
                ev = self.eval_expr(elt, env, depth + 1)
                nxt_t: List[Tuple[Tuple[Any, ...], str]] = []
                for tup, tc in acc_t:
                    for v, vc in ev:
                        if not _conds_compatible(tc, vc):
                            continue
                        nxt_t.append((tup + (v,), _combine_conds(tc, vc)))
                        if len(nxt_t) >= MAX_INTERNAL_VARIANTS:
                            break
                    if len(nxt_t) >= MAX_INTERNAL_VARIANTS:
                        break
                acc_t = nxt_t
            return [(t, c) for t, c in acc_t]

        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                if node.value.id in ("self", "cls") and node.attr in self.class_consts:
                    return [(self.class_consts[node.attr], "base")]
            base_vals = self.eval_expr(node.value, env, depth + 1)
            out_attr: List[Tuple[Any, str]] = []
            for bv, bc in base_vals:
                if isinstance(bv, type) and issubclass(bv, enum.Enum) and hasattr(bv, node.attr):
                    out_attr.append((getattr(bv, node.attr), bc))
                elif isinstance(bv, enum.Enum) and node.attr == "value":
                    out_attr.append((bv.value, bc))
                else:
                    out_attr.append((DYN_UNKNOWN, bc))
            return _dedup_variants(out_attr)

        if isinstance(node, ast.Subscript):
            base_vals = self.eval_expr(node.value, env, depth + 1)
            sl = node.slice
            if hasattr(ast, "Index") and isinstance(sl, ast.Index):
                sl = sl.value  # type: ignore[attr-defined]
            key_vals = self.eval_expr(sl, env, depth + 1)
            out_sub: List[Tuple[Any, str]] = []
            for bv, bc in base_vals:
                if isinstance(bv, dict):
                    for kv, kc in key_vals:
                        cc = _combine_conds(bc, kc)
                        if not isinstance(kv, _DynToken) and kv in bv:
                            out_sub.append((bv[kv], cc))
                        else:
                            for dk, dv in list(bv.items())[:MAX_INTERNAL_VARIANTS]:
                                out_sub.append((dv, _combine_conds(cc, f"key={dk!r}")))
                elif isinstance(bv, (tuple, list)):
                    for kv, kc in key_vals:
                        if isinstance(kv, int) and -len(bv) <= kv < len(bv):
                            out_sub.append((bv[kv], _combine_conds(bc, kc)))
            return _dedup_variants(out_sub) if out_sub else [(DYN_UNKNOWN, "base")]

        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            lvals = self.eval_expr(node.left, env, depth + 1)
            rvals = self.eval_expr(node.right, env, depth + 1)
            out_add: List[Tuple[Any, str]] = []
            for lv, lc in lvals:
                for rv, rc in rvals:
                    if not _conds_compatible(lc, rc):
                        continue
                    cc = _combine_conds(lc, rc)
                    if isinstance(lv, str) and isinstance(rv, str):
                        out_add.append((lv + rv, cc))
                    elif isinstance(lv, list) and isinstance(rv, list):
                        out_add.append((lv + rv, cc))
                    elif isinstance(lv, tuple) and isinstance(rv, tuple):
                        out_add.append((lv + rv, cc))
                    else:
                        out_add.append((self._to_str(lv) + self._to_str(rv), cc))
            return _dedup_variants(out_add)

        if isinstance(node, ast.JoinedStr):
            acc_s: List[Tuple[str, str]] = [("", "base")]
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    acc_s = [(s + part.value, c) for s, c in acc_s]
                elif isinstance(part, ast.FormattedValue):
                    fvals = self.eval_expr(part.value, env, depth + 1)
                    nxt_s: List[Tuple[str, str]] = []
                    for s, sc in acc_s:
                        for fv, fc in fvals:
                            if not _conds_compatible(sc, fc):
                                continue
                            nxt_s.append((s + self._to_str(fv), _combine_conds(sc, fc)))
                            if len(nxt_s) >= MAX_INTERNAL_VARIANTS:
                                break
                        if len(nxt_s) >= MAX_INTERNAL_VARIANTS:
                            break
                    acc_s = _dedup_variants(nxt_s)
            return acc_s

        if isinstance(node, ast.IfExp):
            c_txt = self._short_cond(node.test)
            env_body = env
            env_else = env
            if isinstance(node.test, ast.Name) and node.test.id in env:
                vname = node.test.id
                truthy = [(v, c) for v, c in env[vname] if isinstance(v, _DynToken) or bool(v)]
                falsy = [(v, c) for v, c in env[vname] if isinstance(v, _DynToken) or not bool(v)]
                if truthy:
                    env_body = dict(env)
                    env_body[vname] = truthy
                if falsy:
                    env_else = dict(env)
                    env_else[vname] = falsy
            b_vals = self.eval_expr(node.body, env_body, depth + 1)
            e_vals = self.eval_expr(node.orelse, env_else, depth + 1)
            out_ie: List[Tuple[Any, str]] = []
            for v, c in b_vals:
                out_ie.append((v, _combine_conds(c, f"if({c_txt})")))
            for v, c in e_vals:
                out_ie.append((v, _combine_conds(c, f"else({c_txt})")))
            return _dedup_variants(out_ie)

        if isinstance(node, ast.Call):
            return self._eval_call(node, env, depth + 1)

        return [(DYN_UNKNOWN, "base")]

    def _eval_order_by_variants(
        self,
        kw_evals: Dict[str, List[Tuple[Any, str]]],
    ) -> Optional[List[Tuple[str, str]]]:
        """Concretely expand `sql_ranks.order_by(order, direction, alias=..., status=..., code=...)`."""
        _ensure_order_by_helpers()
        if not _TABLE_COLUMNS_MAP or _SQL_RANKS_ORDER_BY is None:
            return None
        alias_vals = kw_evals.get("alias", [])
        status_vals = kw_evals.get("status", [])
        code_vals = kw_evals.get("code", [])
        if not alias_vals or not status_vals or not code_vals:
            return None

        out: List[Tuple[str, str]] = []
        for av, ac in alias_vals:
            if not isinstance(av, str) or "__DYN__" in av:
                continue
            for sv, sc in status_vals:
                if not isinstance(sv, str) or "__DYN__" in sv:
                    continue
                if not _conds_compatible(ac, sc):
                    continue
                for cv, cc in code_vals:
                    if not isinstance(cv, str) or "__DYN__" in cv:
                        continue
                    base_c = _combine_conds(ac, sc)
                    if not _conds_compatible(base_c, cc):
                        continue
                    full_c = _combine_conds(base_c, cc)
                    kind = _infer_table_column_kind_from_code(cv, self.mod_ctx.rel_path)
                    if kind and kind in _TABLE_COLUMNS_MAP:
                        for col_def in _TABLE_COLUMNS_MAP[kind]:
                            sql_ord = getattr(col_def, "sql_order", None)
                            if sql_ord is None:
                                continue
                            try:
                                clause = _SQL_RANKS_ORDER_BY(sql_ord, "asc", alias=av, status=sv, code=cv)
                                out.append((clause, _combine_conds(full_c, f"order={col_def.name!r}")))
                            except Exception:
                                continue
        return _dedup_variants(out) if out else None

    def _eval_call(
        self,
        node: ast.Call,
        env: Dict[str, List[Tuple[Any, str]]],
        depth: int,
    ) -> List[Tuple[Any, str]]:
        # 1. sep.join(...)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "join" and len(node.args) == 1:
            sep_vals = self.eval_expr(node.func.value, env, depth + 1)
            arg = node.args[0]
            if isinstance(arg, (ast.GeneratorExp, ast.ListComp)) and len(arg.generators) == 1:
                gen = arg.generators[0]
                if isinstance(gen.target, ast.Name) and not gen.ifs:
                    iter_vals = self.eval_expr(gen.iter, env, depth + 1)
                    out_comp: List[Tuple[Any, str]] = []
                    for sv, sc in sep_vals:
                        if not isinstance(sv, str):
                            continue
                        for iv, ic in iter_vals:
                            if isinstance(iv, (tuple, list, frozenset, set)) and len(iv) > 0:
                                parts: List[str] = []
                                ok = True
                                for item in iv:
                                    tmp_env = dict(env)
                                    tmp_env[gen.target.id] = [(item, "base")]
                                    ev = self.eval_expr(arg.elt, tmp_env, depth + 1)
                                    if ev and isinstance(ev[0][0], str) and "__DYN__" not in ev[0][0]:
                                        parts.append(ev[0][0])
                                    else:
                                        ok = False
                                        break
                                if ok:
                                    out_comp.append((sv.join(parts), _combine_conds(sc, ic)))
                    if out_comp:
                        return _dedup_variants(out_comp)
            if _is_placeholder_gen_or_mult(arg):
                return [("?", "placeholders")]

            arg_vals = self.eval_expr(arg, env, depth + 1)
            out_join: List[Tuple[Any, str]] = []
            for sv, sc in sep_vals:
                if not isinstance(sv, str):
                    continue
                for av, ac in arg_vals:
                    if not _conds_compatible(sc, ac):
                        continue
                    cc = _combine_conds(sc, ac)
                    if isinstance(av, (list, tuple)):
                        strs = [self._to_str(x) for x in av]
                        out_join.append((sv.join(strs), cc))
                    else:
                        out_join.append((DYN_UNKNOWN, cc))
            return _dedup_variants(out_join) if out_join else [(DYN_UNKNOWN, "base")]

        # 2. str.format(...)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            tmpl_vals = self.eval_expr(node.func.value, env, depth + 1)
            pos_arg_lists = [self.eval_expr(a, env, depth + 1) for a in node.args]
            kw_arg_lists = {kw.arg: self.eval_expr(kw.value, env, depth + 1) for kw in node.keywords if kw.arg}
            out_fmt: List[Tuple[Any, str]] = []
            for tv, tc in tmpl_vals:
                if not isinstance(tv, str):
                    continue
                pargs = [self._to_str(al[0][0]) if al else "__DYN__" for al in pos_arg_lists]
                kwargs = {k: (self._to_str(vl[0][0]) if vl else "__DYN__") for k, vl in kw_arg_lists.items()}
                try:
                    out_fmt.append((tv.format(*pargs, **kwargs), tc))
                except Exception:
                    out_fmt.append((DYN_UNKNOWN, tc))
            return _dedup_variants(out_fmt) if out_fmt else [(DYN_UNKNOWN, "base")]

        # 3. str.replace / strip / lstrip / rstrip / upper / lower
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("strip", "lstrip", "rstrip", "replace", "upper", "lower"):
            bvals = self.eval_expr(node.func.value, env, depth + 1)
            if node.func.attr == "replace" and len(node.args) == 2 and not node.keywords:
                a0 = self.eval_expr(node.args[0], env, depth + 1)
                a1 = self.eval_expr(node.args[1], env, depth + 1)
                if a0 and a1 and isinstance(a0[0][0], str) and isinstance(a1[0][0], str):
                    return [(bv.replace(a0[0][0], a1[0][0]), bc) for bv, bc in bvals if isinstance(bv, str)] or [(DYN_UNKNOWN, "base")]
            elif node.func.attr != "replace" and not node.args and not node.keywords:
                return [(getattr(bv, node.func.attr)(), bc) for bv, bc in bvals if isinstance(bv, str)] or [(DYN_UNKNOWN, "base")]

        # 4. dict.get(key, default)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and len(node.args) >= 1:
            bvals = self.eval_expr(node.func.value, env, depth + 1)
            kvals = self.eval_expr(node.args[0], env, depth + 1)
            dvals = self.eval_expr(node.args[1], env, depth + 1) if len(node.args) >= 2 else [(None, "base")]
            out_get: List[Tuple[Any, str]] = []
            for bv, bc in bvals:
                if isinstance(bv, dict):
                    for kv, kc in kvals:
                        cc = _combine_conds(bc, kc)
                        if not isinstance(kv, _DynToken) and kv in bv:
                            out_get.append((bv[kv], cc))
                        elif not isinstance(kv, _DynToken):
                            for dv, dc in dvals:
                                out_get.append((dv, _combine_conds(cc, dc)))
                        else:
                            for dk, dv in list(bv.items())[:MAX_INTERNAL_VARIANTS]:
                                out_get.append((dv, _combine_conds(cc, f"key={dk!r}")))
            if out_get:
                return _dedup_variants(out_get)

        # 4b. dict.items() / dict.values() / dict.keys()
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("items", "values", "keys") and not node.args:
            bvals = self.eval_expr(node.func.value, env, depth + 1)
            out_dv: List[Tuple[Any, str]] = []
            for bv, bc in bvals:
                if isinstance(bv, dict):
                    if node.func.attr == "items":
                        out_dv.append((tuple(bv.items()), bc))
                    elif node.func.attr == "values":
                        out_dv.append((tuple(bv.values()), bc))
                    else:
                        out_dv.append((tuple(bv.keys()), bc))
            if out_dv:
                return _dedup_variants(out_dv)

        # 5. self._helper(...) / cls._helper(...)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in ("self", "cls")
        ):
            mname = node.func.attr
            arg_evals = [self.eval_expr(a, env, depth + 1) for a in node.args]
            kw_evals = {kw.arg: self.eval_expr(kw.value, env, depth + 1) for kw in node.keywords if kw.arg}
            if self.runtime_cls is not None and hasattr(self.runtime_cls, mname):
                fn_attr = getattr(self.runtime_cls, mname)
                if callable(fn_attr) and all(
                    al and not isinstance(al[0][0], _DynToken) for al in arg_evals
                ) and all(vl and not isinstance(vl[0][0], _DynToken) for vl in kw_evals.values()):
                    ast_m = self.class_methods.get(mname)
                    if ast_m is not None and _is_pure_sql_builder_ast(ast_m):
                        try:
                            res = fn_attr(
                                *[al[0][0] for al in arg_evals],
                                **{k: vl[0][0] for k, vl in kw_evals.items()},
                            )
                            if _is_pure_value(res):
                                return [(res, "base")]
                        except Exception:
                            pass
            if mname in self.class_methods:
                res_v = self._eval_helper_return_variants(
                    self.class_methods[mname], arg_evals, kw_evals, self.mod_ctx, self.class_node, depth + 1
                )
                if res_v:
                    return res_v

        # 6. Local or imported pure SQL helper function call
        if isinstance(node.func, ast.Name):
            fname = node.func.id
            arg_evals = [self.eval_expr(a, env, depth + 1) for a in node.args]
            kw_evals = {kw.arg: self.eval_expr(kw.value, env, depth + 1) for kw in node.keywords if kw.arg}

            # V5: Special concrete expansion for `sql_ranks.order_by(order, direction, alias=..., status=..., code=...)`
            if fname == "order_by" and {"alias", "status", "code"} <= set(kw_evals.keys()):
                ord_variants = self._eval_order_by_variants(kw_evals)
                if ord_variants:
                    return ord_variants

            target_fn_ast: Optional[ast.FunctionDef] = None
            target_mod_ctx: Optional[ModuleContext] = None
            if fname in self.mod_ctx.functions:
                target_fn_ast = self.mod_ctx.functions[fname]
                target_mod_ctx = self.mod_ctx
            elif fname in self.mod_ctx.imported_funcs:
                t_rel, target_fn_ast = self.mod_ctx.imported_funcs[fname]
                t_tree = _get_module_ast(t_rel)
                if t_tree is not None:
                    target_mod_ctx = ModuleContext(t_rel, t_tree)

            all_concrete = (
                all(al and not isinstance(al[0][0], _DynToken) and "__DYN__" not in str(al[0][0]) for al in arg_evals)
                and all(vl and not isinstance(vl[0][0], _DynToken) and "__DYN__" not in str(vl[0][0]) for vl in kw_evals.values())
            )
            if (
                all_concrete
                and fname in self.mod_ctx.runtime_callables
                and (target_fn_ast is None or _is_pure_sql_builder_ast(target_fn_ast))
            ):
                fn_obj = self.mod_ctx.runtime_callables[fname]
                try:
                    arg_combos: List[Tuple[List[Any], str]] = [([], "base")]
                    for al in arg_evals:
                        nxt_c: List[Tuple[List[Any], str]] = []
                        for cur_a, cur_c in arg_combos:
                            for av, ac in al[:MAX_VARIANTS]:
                                if not _conds_compatible(cur_c, ac):
                                    continue
                                nxt_c.append((cur_a + [av], _combine_conds(cur_c, ac)))
                        arg_combos = nxt_c[:MAX_INTERNAL_VARIANTS]
                    kw_fixed = {k: vl[0][0] for k, vl in kw_evals.items()}
                    out_rt: List[Tuple[Any, str]] = []
                    for ca, cc in arg_combos:
                        r = fn_obj(*ca, **kw_fixed)
                        if isinstance(r, str) or (isinstance(r, tuple) and any(isinstance(x, str) for x in r)):
                            out_rt.append((r, cc))
                    if out_rt:
                        return _dedup_variants(out_rt)
                except Exception:
                    pass

            if target_fn_ast is not None and target_mod_ctx is not None:
                res_v = self._eval_helper_return_variants(
                    target_fn_ast, arg_evals, kw_evals, target_mod_ctx, None, depth + 1
                )
                if res_v:
                    return res_v

        return [(DYN_UNKNOWN, "base")]


def _is_sql_call(rel_path: str, node: ast.Call) -> bool:
    if not isinstance(node.func, ast.Attribute):
        return False
    mname = node.func.attr
    if mname not in SQL_CALL_METHODS:
        return False
    if rel_path == "data/repositories/base_repo.py":
        return False
    if not node.args:
        return False
    for kw in node.keywords:
        if kw.arg in NON_SQL_KWARGS:
            return False
    recv = node.func.value
    if isinstance(recv, ast.Name) and recv.id in NON_SQL_RECEIVER_NAMES:
        return False
    if isinstance(recv, ast.Attribute) and recv.attr in NON_SQL_RECEIVER_NAMES:
        return False
    if isinstance(recv, ast.Call):
        if isinstance(recv.func, ast.Name) and "CommandService" in recv.func.id:
            return False
        if isinstance(recv.func, ast.Attribute) and recv.func.attr == "_void_service":
            return False
    if rel_path.startswith("data/"):
        return True
    if isinstance(recv, ast.Name) and recv.id in ("conn", "connection", "cur", "cursor", "dest", "db", "source_conn", "target_conn"):
        return True
    if isinstance(recv, ast.Attribute) and recv.attr in ("conn", "_conn", "connection", "db"):
        return True
    return False


def _collect_sql_sites_in_file(rel_path: str, tree: ast.Module, lines: List[str]) -> List[Dict[str, Any]]:
    mod_ctx = ModuleContext(rel_path, tree)
    sites: List[Dict[str, Any]] = []
    seen_lines: Set[Tuple[int, int]] = set()

    def _visit_block(
        stmts: List[ast.stmt],
        evaluator: VariantEvaluator,
        env: Dict[str, List[Tuple[Any, str]]],
        sym: str,
        fn_node: Optional[ast.AST],
        cls_node: Optional[ast.ClassDef],
    ) -> Dict[str, List[Tuple[Any, str]]]:
        cur_env = copy.deepcopy(env)
        for stmt in stmts:
            _scan_stmt_exprs(stmt, evaluator, cur_env, sym, fn_node, cls_node)

            if isinstance(stmt, ast.If):
                narrow_var, narrow_vals = evaluator._detect_membership_guard(stmt, cur_env)
                if narrow_var is not None and narrow_vals:
                    cur_env[narrow_var] = narrow_vals
                    continue
                c_txt = evaluator._short_cond(stmt.test)
                env_then = _visit_block(stmt.body, evaluator, cur_env, sym, fn_node, cls_node)
                for k, vlist in env_then.items():
                    if k not in cur_env or env_then[k] != cur_env[k]:
                        env_then[k] = [(v, _combine_conds(c, f"if({c_txt})")) for v, c in vlist]
                if stmt.orelse:
                    env_else = _visit_block(stmt.orelse, evaluator, cur_env, sym, fn_node, cls_node)
                    for k, vlist in env_else.items():
                        if k not in cur_env or env_else[k] != cur_env[k]:
                            env_else[k] = [(v, _combine_conds(c, f"else({c_txt})")) for v, c in vlist]
                else:
                    env_else = cur_env
                cur_env = evaluator._merge_envs(env_then, env_else)
            elif isinstance(stmt, ast.For):
                loop_env = _bind_iter_target(stmt.target, stmt.iter, evaluator, cur_env)
                loop_after = _visit_block(stmt.body, evaluator, loop_env, sym, fn_node, cls_node)
                cur_env = evaluator._merge_envs(cur_env, loop_after)
                if stmt.orelse:
                    _visit_block(stmt.orelse, evaluator, cur_env, sym, fn_node, cls_node)
            elif isinstance(stmt, ast.While):
                body_after = _visit_block(stmt.body, evaluator, cur_env, sym, fn_node, cls_node)
                cur_env = evaluator._merge_envs(cur_env, body_after)
            elif isinstance(stmt, ast.With):
                cur_env = _visit_block(stmt.body, evaluator, cur_env, sym, fn_node, cls_node)
            elif isinstance(stmt, ast.Try):
                e_body = _visit_block(stmt.body, evaluator, cur_env, sym, fn_node, cls_node)
                e_all = e_body
                for h in stmt.handlers:
                    e_h = _visit_block(h.body, evaluator, cur_env, sym, fn_node, cls_node)
                    e_all = evaluator._merge_envs(e_all, e_h)
                if stmt.orelse:
                    e_all = _visit_block(stmt.orelse, evaluator, e_all, sym, fn_node, cls_node)
                if stmt.finalbody:
                    e_all = _visit_block(stmt.finalbody, evaluator, e_all, sym, fn_node, cls_node)
                cur_env = e_all
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sub_sym = f"{sym}.{stmt.name}" if sym != "<module>" else stmt.name
                _visit_block(stmt.body, evaluator, cur_env, sub_sym, stmt, cls_node)
            else:
                cur_env = evaluator.exec_stmt(stmt, cur_env, 0)
        return cur_env

    def _bind_pattern(target: ast.AST, value: Any, cond: str, acc: Dict[str, List[Tuple[Any, str]]]) -> None:
        if isinstance(target, ast.Name):
            if target.id != "_":
                acc[target.id].append((value, cond))
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (tuple, list)):
            for t_elt, v_elt in zip(target.elts, value):
                _bind_pattern(t_elt, v_elt, cond, acc)

    def _bind_iter_target(
        target: ast.AST,
        iter_expr: ast.AST,
        evaluator: VariantEvaluator,
        env: Dict[str, List[Tuple[Any, str]]],
    ) -> Dict[str, List[Tuple[Any, str]]]:
        out_env = copy.deepcopy(env)
        iter_vals = evaluator.eval_expr(iter_expr, out_env, 0)
        acc: Dict[str, List[Tuple[Any, str]]] = defaultdict(list)
        for iv, _ in iter_vals:
            if isinstance(iv, (tuple, list, frozenset, set)):
                for idx_i, item in enumerate(list(iv)[:MAX_LOOP_ITEMS]):
                    _bind_pattern(target, item, f"loop_item={idx_i!r}", acc)
        for k, vlist in acc.items():
            out_env[k] = _dedup_variants(vlist, limit=MAX_LOOP_ITEMS)
        return out_env

    def _scan_expr_node(
        expr: ast.AST,
        evaluator: VariantEvaluator,
        env: Dict[str, List[Tuple[Any, str]]],
        sym: str,
        fn_node: Optional[ast.AST],
        cls_node: Optional[ast.ClassDef],
    ) -> None:
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_env = copy.deepcopy(env)
            for gen in expr.generators:
                _scan_expr_node(gen.iter, evaluator, comp_env, sym, fn_node, cls_node)
                comp_env = _bind_iter_target(gen.target, gen.iter, evaluator, comp_env)
                for if_c in gen.ifs:
                    _scan_expr_node(if_c, evaluator, comp_env, sym, fn_node, cls_node)
            if isinstance(expr, ast.DictComp):
                _scan_expr_node(expr.key, evaluator, comp_env, sym, fn_node, cls_node)
                _scan_expr_node(expr.value, evaluator, comp_env, sym, fn_node, cls_node)
            else:
                _scan_expr_node(expr.elt, evaluator, comp_env, sym, fn_node, cls_node)
            return

        if isinstance(expr, ast.Call) and _is_sql_call(rel_path, expr):
            key = (expr.lineno, expr.col_offset)
            if key not in seen_lines:
                seen_lines.add(key)
                raw_variants = evaluator.eval_expr(expr.args[0], env, 0)
                str_variants: List[Tuple[str, str]] = []
                for v, c in raw_variants:
                    if isinstance(v, str):
                        str_variants.append((v, c))
                    elif isinstance(v, _DynToken):
                        str_variants.append(("__DYN__", c))
                if not str_variants:
                    str_variants = [("__DYN__", "unresolved")]
                sites.append({
                    "path": rel_path,
                    "line": expr.lineno,
                    "col": expr.col_offset,
                    "symbol": sym,
                    "method": expr.func.attr,
                    "raw_variants": _dedup_variants(str_variants, limit=MAX_VARIANTS),
                    "call_node": expr,
                    "fn_node": fn_node,
                    "cls_node": cls_node,
                    "snippet": common.snippet_at(lines, expr.lineno),
                })
        for child in ast.iter_child_nodes(expr):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _scan_expr_node(child, evaluator, env, sym, fn_node, cls_node)

    def _scan_stmt_exprs(
        stmt: ast.stmt,
        evaluator: VariantEvaluator,
        env: Dict[str, List[Tuple[Any, str]]],
        sym: str,
        fn_node: Optional[ast.AST],
        cls_node: Optional[ast.ClassDef],
    ) -> None:
        if isinstance(stmt, ast.If):
            _scan_expr_node(stmt.test, evaluator, env, sym, fn_node, cls_node)
        elif isinstance(stmt, ast.For):
            _scan_expr_node(stmt.iter, evaluator, env, sym, fn_node, cls_node)
        elif isinstance(stmt, ast.While):
            _scan_expr_node(stmt.test, evaluator, env, sym, fn_node, cls_node)
        elif isinstance(stmt, ast.With):
            for item in stmt.items:
                _scan_expr_node(item.context_expr, evaluator, env, sym, fn_node, cls_node)
        elif isinstance(stmt, (ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pass
        else:
            for child in ast.iter_child_nodes(stmt):
                _scan_expr_node(child, evaluator, env, sym, fn_node, cls_node)

    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            ev = VariantEvaluator(mod_ctx, stmt)
            base_env = ev.initial_env()
            for m in stmt.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _visit_block(m.body, ev, base_env, f"{stmt.name}.{m.name}", m, stmt)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ev = VariantEvaluator(mod_ctx, None)
            _visit_block(stmt.body, ev, ev.initial_env(), stmt.name, stmt, None)
        else:
            ev = VariantEvaluator(mod_ctx, None)
            _scan_stmt_exprs(stmt, ev, ev.initial_env(), "<module>", None, None)

    return sites


# ==============================================================================
# 6. Safe Normalization (NO ORDER BY 1!), Typed Sample Binds & EQP Execution
# ==============================================================================

def _is_ddl_or_tx(sql: str) -> Optional[str]:
    head = _strip_sql_leading_comments(sql).upper()
    if not head:
        return None
    for pref in ("CREATE ", "DROP ", "ALTER "):
        if head.startswith(pref):
            return "ddl"
    if head.startswith("PRAGMA "):
        return "pragma"
    for pref in ("BEGIN", "COMMIT", "END TRANSACTION", "ROLLBACK", "SAVEPOINT ", "RELEASE ", "VACUUM", "ANALYZE", "ATTACH ", "DETACH ", "REINDEX"):
        if head.startswith(pref):
            return "tx_or_admin"
    return None


def _normalize_safe_non_predicate_slots(sql: str) -> Tuple[str, Dict[str, bool]]:
    """
    V5: ONLY normalize `IN (__DYN__)` and `LIMIT/OFFSET __DYN__`.
    NEVER replace `WHERE __DYN__` with `1=1` AND NEVER replace `ORDER BY __DYN__` with `ORDER BY 1`!
    """
    flags = {
        "normalized_in": False,
        "normalized_limit_offset": False,
    }
    if "__DYN__" not in sql:
        return sql, flags

    out = sql
    new_out = re.sub(r"\bIN\s*\(\s*__DYN__\s*\)", "IN (?)", out, flags=re.IGNORECASE)
    if new_out != out:
        flags["normalized_in"] = True
        out = new_out

    new_out = re.sub(r"\bLIMIT\s+__DYN__\b", "LIMIT ?", out, flags=re.IGNORECASE)
    if new_out != out:
        flags["normalized_limit_offset"] = True
        out = new_out

    new_out = re.sub(r"\bOFFSET\s+__DYN__\b", "OFFSET ?", out, flags=re.IGNORECASE)
    if new_out != out:
        flags["normalized_limit_offset"] = True
        out = new_out

    return out, flags


def _infer_param_value(
    tokens: List[Tuple[str, str]],
    idx: int,
    tables: Dict[str, Dict[str, Any]],
    alias_to_table: Dict[str, str],
) -> Any:
    """Bind realistic typed non-null values (`1`, `'a'`, `'["a"]'`, `50`, `0`) to avoid partial-index distortion."""
    # 1. LIMIT / OFFSET
    if idx >= 1 and tokens[idx - 1][0] == "WORD":
        prev_u = tokens[idx - 1][1].upper()
        if prev_u == "LIMIT":
            return 50
        if prev_u == "OFFSET":
            return 0
    # 2. json_each(?) / json_*
    if idx >= 2 and tokens[idx - 1] == ("PUNCT", "(") and tokens[idx - 2][0] == "WORD":
        fn_u = tokens[idx - 2][1].upper()
        if fn_u in ("JSON_EACH", "JSON_TREE", "JSON_EXTRACT", "JSON_TYPE", "JSON_VALID", "JSON_ARRAY_LENGTH"):
            return '["a"]'
    # 3. Named parameter name hints
    if tokens[idx][0] == "NPARAM":
        nlow = tokens[idx][1][1:].lower()
        if any(k in nlow for k in ("ids", "refs", "versions", "keys", "json", "list")):
            # If inside json_each(:versions) already handled above; check if named param used in json_each anywhere
            pass
        if nlow in NUMERIC_COL_EXACT or nlow.endswith(NUMERIC_COL_SUFFIXES):
            return 1
    # 4. Look backwards for comparison `col OP ?` or `alias.col OP ?`
    j = idx - 1
    while j >= 0 and tokens[j][0] == "PUNCT" and tokens[j][1] in ("=", "<", ">", "!", "+"):
        j -= 1
    if j >= 0 and tokens[j][0] == "WORD" and tokens[j][1].upper() in ("BETWEEN", "AND", "LIKE", "GLOB"):
        if tokens[j][1].upper() in ("LIKE", "GLOB"):
            return "a%"
        j -= 1
    if j >= 0 and tokens[j][0] in ("WORD", "DIDENT"):
        col_name = _unquote_ident(tokens[j])
        tbl_name: Optional[str] = None
        if j >= 2 and tokens[j - 1] == ("PUNCT", ".") and tokens[j - 2][0] in ("WORD", "DIDENT"):
            al = _unquote_ident(tokens[j - 2])
            tbl_name = alias_to_table.get(al)
        if tbl_name and tbl_name in tables and col_name in tables[tbl_name]["columns"]:
            ctype = tables[tbl_name]["columns"][col_name]["type"].upper()
            if any(tok in ctype for tok in NUMERIC_TYPE_TOKENS):
                return 1
            return "a"
        # Unambiguous column match across referenced tables
        for tbl in set(alias_to_table.values()):
            if tbl in tables and col_name in tables[tbl]["columns"]:
                ctype = tables[tbl]["columns"][col_name]["type"].upper()
                if any(tok in ctype for tok in NUMERIC_TYPE_TOKENS):
                    return 1
                return "a"
        clow = col_name.lower()
        if clow in NUMERIC_COL_EXACT or clow.endswith(NUMERIC_COL_SUFFIXES):
            return 1
    # 5. Safe non-null string default (NEVER None, avoiding NULL comparison & partial-index distortion!)
    return "a"


def _build_bind_params(
    sql: str,
    tables: Dict[str, Dict[str, Any]],
    alias_to_table: Dict[str, str],
) -> Any:
    tokens = _scan_sql_tokens(sql)
    has_named = any(k == "NPARAM" for k, _ in tokens)
    has_pos = any(k == "QPARAM" for k, _ in tokens)

    if has_named and not has_pos:
        named: Dict[str, Any] = {}
        for idx, (k, txt) in enumerate(tokens):
            if k == "NPARAM":
                name = txt[1:]
                val = _infer_param_value(tokens, idx, tables, alias_to_table)
                # Prefer json_each value '["a"]' if this named param is used in json_each anywhere
                if name not in named or val == '["a"]':
                    named[name] = val
        return named

    if has_pos:
        pos_list: List[Any] = []
        max_num = 0
        numbered: Dict[int, Any] = {}
        for idx, (k, txt) in enumerate(tokens):
            if k == "QPARAM":
                val = _infer_param_value(tokens, idx, tables, alias_to_table)
                if len(txt) > 1:
                    num = int(txt[1:])
                    max_num = max(max_num, num)
                    numbered[num] = val
                else:
                    pos_list.append(val)
        if numbered:
            total = max(max_num, len(pos_list))
            arr: List[Any] = ["a"] * total
            for i_p, v in enumerate(pos_list):
                if i_p < total:
                    arr[i_p] = v
            for num, v in numbered.items():
                arr[num - 1] = v
            return tuple(arr)
        return tuple(pos_list)

    return ()


def _execute_with_auto_bind(
    conn: sqlite3.Connection,
    sql: str,
    tables: Dict[str, Dict[str, Any]],
    alias_to_table: Dict[str, str],
) -> Tuple[Optional[sqlite3.Cursor], Any, Optional[str]]:
    params = _build_bind_params(sql, tables, alias_to_table)
    try:
        if params == ():
            cur = conn.execute(sql)
        else:
            cur = conn.execute(sql, params)
        return cur, params, None
    except sqlite3.ProgrammingError as exc:
        msg = str(exc)
        m = re.search(r"uses\s+(\d+)", msg)
        if m:
            n = int(m.group(1))
            fallback = ("a",) * n
            try:
                cur = conn.execute(sql, fallback)
                return cur, fallback, None
            except sqlite3.Error as exc2:
                return None, fallback, f"{type(exc2).__name__}: {exc2}"
        return None, params, f"{type(exc).__name__}: {exc}"
    except sqlite3.Error as exc:
        return None, params, f"{type(exc).__name__}: {exc}"


# ==============================================================================
# 7. Precision-Hardened EQP Tree Parser & Outer LIMIT / Overflow Guard Detection
# ==============================================================================

def _parse_table_aliases_simple(sql: str, known_tables: Set[str]) -> Tuple[Dict[str, str], Set[str], Set[str]]:
    alias_to_table: Dict[str, str] = {}
    left_join_aliases: Set[str] = set()
    main_tables: Set[str] = set()
    pattern = re.compile(
        r'\b(LEFT\s+(?:OUTER\s+)?JOIN|INNER\s+JOIN|CROSS\s+JOIN|JOIN|FROM|UPDATE|INTO)\s+"?([A-Za-z_][A-Za-z0-9_]*)"?(?:\s+(?:AS\s+)?"?([A-Za-z_][A-Za-z0-9_]*)"?)?',
        re.IGNORECASE,
    )
    for m in pattern.finditer(sql):
        kw = m.group(1).upper()
        tbl = m.group(2)
        alias = m.group(3)
        if tbl not in known_tables:
            continue
        is_left = kw.startswith("LEFT")
        if alias and alias.upper() not in SQL_KEYWORDS:
            alias_to_table[alias] = tbl
            if is_left:
                left_join_aliases.add(alias)
        alias_to_table[tbl] = tbl
        if is_left:
            left_join_aliases.add(tbl)
        else:
            main_tables.add(tbl)
    return alias_to_table, left_join_aliases, main_tables


def _has_outermost_limit(sql: str) -> bool:
    """True iff the outermost SELECT/compound query has a top-level (depth 0) LIMIT clause."""
    tokens = _scan_sql_tokens(sql)
    depth = 0
    # Skip leading WITH (...) CTE definitions at depth 0
    for tok in tokens:
        if tok == ("PUNCT", "("):
            depth += 1
        elif tok == ("PUNCT", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and tok[0] == "WORD" and tok[1].upper() == "LIMIT":
            return True
    return False


def _is_limit_plus_one_overflow_guard(call_node: ast.Call, fn_node: Optional[ast.AST]) -> bool:
    """
    Detect `limit + 1` / `cap + 1` / `MAX_* + 1` overflow guard pattern at the SQL callsite!
    e.g. `params + (limit + 1,)`, `(draft_ref, MAX_WINDOW_OPERATIONS + 1)`, or `fetch_limit = limit + 1`.
    """
    def _is_add_one(expr: ast.AST) -> bool:
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            if isinstance(expr.right, ast.Constant) and expr.right.value == 1:
                return True
            if isinstance(expr.left, ast.Constant) and expr.left.value == 1:
                return True
        return False

    # 1. Direct `+ 1` in call arguments (args[1:] or keywords)
    for arg in call_node.args[1:]:
        for sub in ast.walk(arg):
            if _is_add_one(sub):
                return True
    for kw in call_node.keywords:
        for sub in ast.walk(kw.value):
            if _is_add_one(sub):
                return True

    # 2. Variable assigned `... + 1` in enclosing function and passed as SQL param
    if fn_node is not None:
        plus_one_vars: Set[str] = set()
        for sub in ast.walk(fn_node):
            if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                if _is_add_one(sub.value):
                    plus_one_vars.add(sub.targets[0].id)
        if plus_one_vars:
            for arg in call_node.args[1:]:
                for sub in ast.walk(arg):
                    if isinstance(sub, ast.Name) and sub.id in plus_one_vars:
                        return True
    return False


def _parse_eqp_tree(
    eqp_rows: List[Tuple[int, int, int, str]],
    alias_to_table: Dict[str, str],
    known_tables: Set[str],
    tables: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Parse SQLite 3.35.5 EQP tree `(id, parent, notused, detail)` into precision-hardened V5 signals:
      - base_table_scans: ONLY base-table SCAN TABLE without USING on fact/master_template
      - list_subquery_index_scans: ONLY LIST SUBQUERY -> SCAN TABLE <T> USING [COVERING] INDEX on fact/master_template
      - base_table_auto_indexes: ONLY base-table AUTOMATIC index (NEVER SEARCH SUBQUERY)
      - subquery_auto_indexes: informational only (NEVER emitted as hit)
      - outer_temp_btree_order_by: True iff USE TEMP B-TREE FOR ORDER BY is at outermost query level (parent == 0 or top compound)
    """
    node_by_id: Dict[int, Tuple[int, int, str]] = {}
    for row in eqp_rows:
        nid, pid, _nu, det = int(row[0]), int(row[1]), int(row[2]), str(row[3])
        node_by_id[nid] = (pid, _nu, det)

    def _has_ancestor(nid: int, pred) -> Optional[str]:
        cur = nid
        visited: Set[int] = set()
        while cur in node_by_id and cur not in visited:
            visited.add(cur)
            pid, _, _ = node_by_id[cur]
            if pid in node_by_id:
                pdet = node_by_id[pid][2]
                if pred(pdet):
                    return pdet
                cur = pid
            else:
                break
        return None

    def _is_inside_non_outer_subquery(nid: int) -> bool:
        return _has_ancestor(
            nid,
            lambda d: any(
                k in d.upper()
                for k in ("SUBQUERY", "MATERIALIZE", "CO-ROUTINE")
            ) and not d.upper().startswith("LEFT-MOST SUBQUERY"),
        ) is not None

    scan_re = re.compile(r"^SCAN\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)(?:\s+AS\s+([A-Za-z_][A-Za-z0-9_]*))?", re.IGNORECASE)
    auto_re = re.compile(r"^(?:SEARCH|SCAN)\s+(TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)\b.*\bAUTOMATIC\s+(?:PARTIAL\s+)?(?:COVERING\s+)?INDEX\b", re.IGNORECASE)

    base_table_scans: List[Dict[str, str]] = []
    seen_base_scans: Set[str] = set()
    list_subquery_index_scans: List[Dict[str, str]] = []
    seen_list_scans: Set[Tuple[str, str]] = set()
    base_table_auto_indexes: List[str] = []
    subquery_auto_indexes: List[str] = []
    outer_temp_btree_order_by = False

    for row in eqp_rows:
        nid, pid, _nu, raw_det = int(row[0]), int(row[1]), int(row[2]), str(row[3])
        line = raw_det.strip()
        up = line.upper()

        # 1. AUTOMATIC INDEX: split base-table vs subquery
        if re.search(r"\bAUTOMATIC\s+(?:PARTIAL\s+)?(?:COVERING\s+)?INDEX\b", up):
            if re.match(r"^(?:SEARCH|SCAN)\s+SUBQUERY\b", up):
                subquery_auto_indexes.append(line)
            else:
                am = auto_re.match(line)
                if am and am.group(2).upper() != "SUBQUERY":
                    base_table_auto_indexes.append(line)
                else:
                    subquery_auto_indexes.append(line)

        # 2. Outer USE TEMP B-TREE FOR ORDER BY (only when NOT inside a nested subquery/CTE materialization)
        if "USE TEMP B-TREE FOR ORDER BY" in up:
            if pid == 0 or not _is_inside_non_outer_subquery(nid):
                outer_temp_btree_order_by = True

        # 3. SCAN TABLE checks
        m = scan_re.match(line)
        if m:
            ident = m.group(1)
            if ident.upper() in ("SUBQUERY", "CONSTANT") or "VIRTUAL TABLE" in up:
                continue
            tbl = ident if ident in known_tables else alias_to_table.get(ident)
            if not tbl or tbl not in tables:
                continue
            tier = tables[tbl]["tier"]
            if "USING " in up:
                # Check if directly under a LIST SUBQUERY (full index scan inside LIST SUBQUERY, e.g. preflight:131!)
                if tier in ("fact", "master_template") and ("USING INDEX" in up or "USING COVERING INDEX" in up):
                    list_anc = _has_ancestor(nid, lambda d: "LIST SUBQUERY" in d.upper())
                    if list_anc is not None:
                        lk = (tbl, line)
                        if lk not in seen_list_scans:
                            seen_list_scans.add(lk)
                            list_subquery_index_scans.append({
                                "table": tbl,
                                "table_tier": tier,
                                "list_subquery": list_anc,
                                "plan_line": line,
                            })
                continue

            # Unindexed base-table SCAN TABLE (NO USING!) on fact or master_template
            if tier in ("fact", "master_template"):
                if tbl not in seen_base_scans:
                    seen_base_scans.add(tbl)
                    base_table_scans.append({
                        "table": tbl,
                        "table_tier": tier,
                        "plan_line": line,
                    })

    return {
        "base_table_scans": base_table_scans,
        "list_subquery_index_scans": list_subquery_index_scans,
        "base_table_auto_indexes": base_table_auto_indexes,
        "subquery_auto_indexes": subquery_auto_indexes,
        "outer_temp_btree_order_by": outer_temp_btree_order_by,
    }


# ==============================================================================
# 8. SELECT * Unused JSON Columns Analyzer (`v5_select_star_unused_json_cols`)
# ==============================================================================

def _select_star_targets(sql: str, alias_to_table: Dict[str, str], main_tables: Set[str]) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    for m in re.finditer(r"\bSELECT\s+(?:DISTINCT\s+)?(.*?)\bFROM\b", sql, re.IGNORECASE | re.DOTALL):
        proj = m.group(1)
        proj_no_agg = re.sub(r"\b(?:COUNT|SUM|AVG|MIN|MAX)\s*\([^)]*\)", "", proj, flags=re.IGNORECASE)
        for sm in re.finditer(r"(?:([A-Za-z_][A-Za-z0-9_]*)\.)?\*", proj_no_agg):
            alias = sm.group(1)
            if alias:
                tbl = alias_to_table.get(alias)
                if tbl:
                    found.append((f"{alias}.*", tbl))
            else:
                after = sql[m.end():m.end() + 120]
                fm = re.match(r'\s*"?([A-Za-z_][A-Za-z0-9_]*)"?', after)
                if fm and fm.group(1) in alias_to_table:
                    found.append(("*", alias_to_table[fm.group(1)]))
                elif len(main_tables) == 1:
                    found.append(("*", next(iter(main_tables))))
    seen: Set[Tuple[str, str]] = set()
    out: List[Tuple[str, str]] = []
    for item in found:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _collect_string_literals_in_ast(node: ast.AST) -> Set[str]:
    lits: Set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            lits.add(sub.value)
    return lits


def _build_method_caller_index(
    prod_files: Sequence[str],
    parsed_py_cache: Dict[str, Tuple[ast.Module, List[str]]],
) -> Dict[str, List[Tuple[str, ast.AST]]]:
    """Map callable name -> list of (rel_path, enclosing_func_or_module_ast) where
    either `.name(...)` OR bare `name(...)` is called.
    """
    caller_index: Dict[str, List[Tuple[str, ast.AST]]] = defaultdict(list)
    for rel in prod_files:
        tree, _ = parsed_py_cache[rel]
        seen_in_file: Set[Tuple[str, int]] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            mname: Optional[str] = None
            if isinstance(node.func, ast.Attribute):
                mname = node.func.attr
            elif isinstance(node.func, ast.Name):
                mname = node.func.id
            if not mname:
                continue
            # Find enclosing function or module
            cur: ast.AST = node
            enclosing: ast.AST = tree
            while hasattr(cur, "_parent"):
                cur = cur._parent
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    enclosing = cur
                    break
            key = (mname, id(enclosing))
            if key not in seen_in_file:
                seen_in_file.add(key)
                caller_index[mname].append((rel, enclosing))
    return caller_index


_WHOLE_ROW_CONSUMER_HINTS = frozenset({
    "fact_value",
    "issue_write_context",
    "validate_write_context",
    "confirm",
    "for_snapshot",
    "bind_read_snapshot",
    "rebind_read_snapshot",
    "canonical",
    "dumps",
    "hashlib",
    "sha256",
    "shift_pattern_fields",
    "decode_periods",
})


def _detect_indirect_or_whole_row_escape(
    fn_node: Optional[ast.AST],
    return_kind: str,
    rel_path: str,
    symbol: str,
    cls_node: Optional[ast.ClassDef],
    parsed_py_cache: Dict[str, Tuple[ast.Module, List[str]]],
    caller_index: Dict[str, List[Tuple[str, ast.AST]]],
) -> Tuple[bool, List[str]]:
    """Return `(is_indirect_or_unproven, reasons)` when fetched raw rows escape the method
    and flow into indirect/whole-row consumers (returning containers, passing row dicts to
    downstream helpers/serializers/write-context signing, or unresolved/unclosed callers)
    such that static analysis CANNOT prove non-consumption of `*_json` columns.
    """
    reasons: List[str] = []
    exports_raw_row = return_kind in ("direct_row", "direct_rows", "direct_cursor")
    if not exports_raw_row and fn_node is not None:
        for sub in ast.walk(fn_node):
            if isinstance(sub, (ast.Yield, ast.YieldFrom)):
                exports_raw_row = True
                break
            if isinstance(sub, ast.Return) and sub.value is not None:
                rv = sub.value
                # Returning a raw row, generator/list/dict of raw rows, or container holding rows
                for s2 in ast.walk(rv):
                    if isinstance(s2, (ast.GeneratorExp, ast.DictComp, ast.ListComp)):
                        exports_raw_row = True
                        break
                    if isinstance(s2, ast.Call) and isinstance(s2.func, ast.Name) and s2.func.id == "dict":
                        exports_raw_row = True
                        break
                    if isinstance(s2, (ast.Name, ast.Dict, ast.Tuple, ast.List)):
                        exports_raw_row = True
                        break
                if exports_raw_row:
                    break

    if not exports_raw_row:
        # Even if not returned, check if the raw row is passed directly to a whole-row consumer in fn_node
        if fn_node is not None:
            for sub in ast.walk(fn_node):
                if isinstance(sub, ast.Call):
                    cname = sub.func.id if isinstance(sub.func, ast.Name) else (
                        sub.func.attr if isinstance(sub.func, ast.Attribute) else ""
                    )
                    if cname in _WHOLE_ROW_CONSUMER_HINTS:
                        reasons.append(f"whole_row_consumer:{rel_path}:{cname}")
                        return True, reasons
        return False, reasons

    # Method exports raw rows -> check whether ALL callers are strictly closed (never re-exporting,
    # forwarding, or signing/serializing the returned row/container)!
    short_name = symbol.split(".")[-1]
    is_generic_name = short_name in ("get", "values", "items", "keys", "update", "delete", "create", "save", "append")
    cls_name = cls_node.name if cls_node is not None else ""
    mod_stem = os.path.splitext(os.path.basename(rel_path))[0]

    callers: List[Tuple[str, ast.AST]] = []
    for caller_rel, caller_fn in caller_index.get(short_name, []):
        if caller_rel == rel_path and caller_fn is fn_node:
            continue
        if is_generic_name:
            src_txt = common.read_source(caller_rel)
            if cls_name not in src_txt and mod_stem not in src_txt:
                continue
        callers.append((caller_rel, caller_fn))

    if not callers:
        reasons.append(f"exports_raw_row_no_closed_callers:{rel_path}:{short_name}")
        return True, reasons

    for caller_rel, caller_fn in callers:
        if not isinstance(caller_fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            reasons.append(f"module_level_caller_escape:{caller_rel}")
            continue
        # Find local variables receiving the result of `<short_name>(...)`
        tainted_vars: Set[str] = set()
        for sub in ast.walk(caller_fn):
            if isinstance(sub, ast.Call):
                cname = sub.func.attr if isinstance(sub.func, ast.Attribute) else (
                    sub.func.id if isinstance(sub.func, ast.Name) else ""
                )
                if cname == short_name:
                    # Walk up through transparent expression wrappers (`["pattern"]`, `x if cond else {}`, etc.)
                    cur_e: ast.AST = sub
                    p = getattr(cur_e, "_parent", None)
                    while isinstance(p, (ast.Subscript, ast.IfExp, ast.BoolOp, ast.Starred, ast.Attribute)):
                        cur_e = p
                        p = getattr(cur_e, "_parent", None)
                    # Direct return/yield of the call result (or subscript/ternary of it):
                    # e.g. `return self.repo.page_relations(...)["pattern"] if codes else {}`
                    if isinstance(p, (ast.Return, ast.Yield, ast.YieldFrom)):
                        reasons.append(f"caller_reexports:{caller_rel}:{caller_fn.name}")
                    elif isinstance(p, ast.Assign):
                        for t in p.targets:
                            if isinstance(t, ast.Name):
                                tainted_vars.add(t.id)
                            elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                                tainted_vars.add(t.value.id)
                            elif isinstance(t, ast.Tuple):
                                for e in t.elts:
                                    if isinstance(e, ast.Name):
                                        tainted_vars.add(e.id)
                    elif isinstance(p, ast.AnnAssign) and isinstance(p.target, ast.Name):
                        tainted_vars.add(p.target.id)
                    elif isinstance(p, ast.Call):
                        # Directly passed as argument to another function: `foo(repo.page_relations(...))`
                        outer_name = p.func.attr if isinstance(p.func, ast.Attribute) else (
                            p.func.id if isinstance(p.func, ast.Name) else "call"
                        )
                        reasons.append(f"caller_forwards_arg:{caller_rel}:{caller_fn.name}->{outer_name}")
                    elif isinstance(p, (ast.Dict, ast.List, ast.Tuple, ast.ListComp, ast.DictComp, ast.GeneratorExp)):
                        reasons.append(f"caller_embeds_container:{caller_rel}:{caller_fn.name}")
                    elif isinstance(p, ast.For) and p.iter is cur_e:
                        if isinstance(p.target, ast.Name):
                            tainted_vars.add(p.target.id)

        # Propagate tainted_vars through assignments, subscript stores, and loops
        changed_t = True
        while changed_t:
            changed_t = False
            for sub in ast.walk(caller_fn):
                if isinstance(sub, ast.Assign):
                    rhs_names = {n.id for n in ast.walk(sub.value) if isinstance(n, ast.Name)}
                    if rhs_names & tainted_vars:
                        for t in sub.targets:
                            if isinstance(t, ast.Name) and t.id not in tainted_vars:
                                tainted_vars.add(t.id)
                                changed_t = True
                            elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id not in tainted_vars:
                                tainted_vars.add(t.value.id)
                                changed_t = True
                elif isinstance(sub, ast.For):
                    iter_names = {n.id for n in ast.walk(sub.iter) if isinstance(n, ast.Name)}
                    if iter_names & tainted_vars and isinstance(sub.target, ast.Name) and sub.target.id not in tainted_vars:
                        tainted_vars.add(sub.target.id)
                        changed_t = True

        # Check if any tainted var escapes via Return, Call arg (whole-row pass), Attribute store, or Dict/List
        for sub in ast.walk(caller_fn):
            if isinstance(sub, ast.Return) and sub.value is not None:
                rv_names = {n.id for n in ast.walk(sub.value) if isinstance(n, ast.Name)}
                if rv_names & tainted_vars:
                    reasons.append(f"caller_returns_row_container:{caller_rel}:{caller_fn.name}")
            elif isinstance(sub, ast.Call):
                cname = sub.func.attr if isinstance(sub.func, ast.Attribute) else (
                    sub.func.id if isinstance(sub.func, ast.Name) else ""
                )
                for arg in list(sub.args) + [kw.value for kw in sub.keywords]:
                    if isinstance(arg, ast.Name) and arg.id in tainted_vars:
                        reasons.append(f"caller_passes_row:{caller_rel}:{caller_fn.name}->{cname}")
                    elif isinstance(arg, ast.Subscript) and isinstance(arg.value, ast.Name) and arg.value.id in tainted_vars:
                        # Passing sub-container (e.g. `relations["shift_pattern"]` or `row`) to another function
                        if cname in _WHOLE_ROW_CONSUMER_HINTS or not isinstance(_subscript_slice_simple(arg), str):
                            reasons.append(f"caller_passes_subcontainer:{caller_rel}:{caller_fn.name}->{cname}")
                    elif cname in _WHOLE_ROW_CONSUMER_HINTS:
                        arg_names = {n.id for n in ast.walk(arg) if isinstance(n, ast.Name)}
                        if arg_names & tainted_vars:
                            reasons.append(f"whole_row_consumer:{caller_rel}:{caller_fn.name}->{cname}")
            elif isinstance(sub, ast.Assign):
                rhs_names = {n.id for n in ast.walk(sub.value) if isinstance(n, ast.Name)}
                if rhs_names & tainted_vars:
                    for t in sub.targets:
                        if isinstance(t, ast.Attribute):
                            reasons.append(f"caller_stores_attr:{caller_rel}:{caller_fn.name}.{t.attr}")

    return bool(reasons), sorted(set(reasons))


def _subscript_slice_simple(node: ast.Subscript) -> Optional[str]:
    sl = node.slice
    if hasattr(ast, "Index") and isinstance(sl, ast.Index):
        sl = sl.value
    if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
        return sl.value
    return None


def _check_json_cols_consumed(
    json_cols: List[str],
    fn_node: Optional[ast.AST],
    cls_node: Optional[ast.ClassDef],
    return_kind: str,
    rel_path: str,
    symbol: str,
    parsed_py_cache: Dict[str, Tuple[ast.Module, List[str]]],
    caller_index: Dict[str, List[Tuple[str, ast.AST]]],
) -> Tuple[List[str], List[str], List[str], str]:
    """
    Check which `*_json` columns of the `SELECT *` table are consumed in:
      1. The enclosing method/function
      2. Same-class helper methods (`self._header(row, ...)`, `self._latest(row)`, etc.) recursively up to depth 3
      3. Same-module helper functions called by the enclosing method
      4. Downstream callers across production files (including bare function wrappers like `require_scenario_header`)
    Also detects indirect/whole-row escapes (returning raw row containers, passing rows to helpers/signing/hashing
    like `shift_pattern_fields` or `WriteBinding.confirm`/`fact_value`) and classifies unproven non-consumption as
    `unknown_indirect_consumption` rather than confirmed unused!
    Returns (consumed_cols, unused_cols, evidence_sources, status) where status is one of:
      - "all_consumed"
      - "unknown_indirect_consumption"
      - "confirmed_unused"
    """
    target_set = set(json_cols)
    consumed: Set[str] = set()
    evidence: List[str] = []

    mod_tree, _ = parsed_py_cache[rel_path]
    mod_funcs: Dict[str, ast.FunctionDef] = {
        s.name: s for s in mod_tree.body if isinstance(s, ast.FunctionDef)
    }
    cls_methods: Dict[str, ast.FunctionDef] = {}
    if cls_node is not None:
        cls_methods = {
            s.name: s for s in cls_node.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _scan_fn_and_helpers(start_node: ast.AST, label: str, depth: int = 0, visited: Optional[Set[int]] = None) -> None:
        if visited is None:
            visited = set()
        if id(start_node) in visited or depth > 3:
            return
        visited.add(id(start_node))

        lits = _collect_string_literals_in_ast(start_node)
        hit_cols = lits & target_set
        if hit_cols:
            consumed.update(hit_cols)
            evidence.append(f"{label}:{sorted(hit_cols)}")

        # Follow self.<method>(...) and local helper calls
        for sub in ast.walk(start_node):
            if isinstance(sub, ast.Call):
                if (
                    isinstance(sub.func, ast.Attribute)
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id in ("self", "cls")
                    and sub.func.attr in cls_methods
                ):
                    _scan_fn_and_helpers(cls_methods[sub.func.attr], f"self.{sub.func.attr}", depth + 1, visited)
                elif isinstance(sub.func, ast.Name) and sub.func.id in mod_funcs:
                    _scan_fn_and_helpers(mod_funcs[sub.func.id], sub.func.id, depth + 1, visited)

    if fn_node is not None:
        _scan_fn_and_helpers(fn_node, symbol, 0)

    # Check if method returns raw rows (direct_row/direct_rows, dict/list/gen of raw rows, or result[k].append(row))
    exports_raw_row = return_kind in ("direct_row", "direct_rows", "direct_cursor")
    if not exports_raw_row and fn_node is not None:
        for sub in ast.walk(fn_node):
            if isinstance(sub, (ast.Yield, ast.YieldFrom)):
                exports_raw_row = True
                break
            if isinstance(sub, ast.Return) and sub.value is not None:
                seg_lits = _collect_string_literals_in_ast(sub.value)
                if not (seg_lits & target_set):
                    for s2 in ast.walk(sub.value):
                        if isinstance(s2, ast.Call) and isinstance(s2.func, ast.Name) and s2.func.id == "dict":
                            exports_raw_row = True
                            break
                        if isinstance(s2, (ast.DictComp, ast.GeneratorExp, ast.ListComp)):
                            exports_raw_row = True
                            break
                        if isinstance(s2, (ast.Tuple, ast.Name, ast.Dict, ast.List)):
                            exports_raw_row = True
                            break

    def _module_import_map(mrel: str) -> Dict[str, Tuple[str, str]]:
        """Map imported local symbol name -> (target_rel, orig_name) within repo."""
        mtree, _ = parsed_py_cache[mrel]
        imap: Dict[str, Tuple[str, str]] = {}
        for st in mtree.body:
            if isinstance(st, ast.ImportFrom):
                trel = _resolve_imported_rel_path(mrel, st.module, st.level)
                if trel and trel in parsed_py_cache:
                    for al in st.names:
                        imap[al.asname or al.name] = (trel, al.name)
        return imap

    def _scan_cross_module(mrel: str, node: ast.AST, label: str, depth: int, visited: Set[Tuple[str, int]]) -> None:
        if depth > 4 or consumed == target_set:
            return
        vk = (mrel, id(node))
        if vk in visited:
            return
        visited.add(vk)

        lits = _collect_string_literals_in_ast(node)
        hc = lits & target_set
        if hc:
            consumed.update(hc)
            evidence.append(f"{label}:{mrel}:{sorted(hc)}")
            if consumed == target_set:
                return

        mtree, _ = parsed_py_cache[mrel]
        mfuncs = {s.name: s for s in mtree.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}
        imap = _module_import_map(mrel)
        p_cls = getattr(node, "_parent", None)
        cls_m: Dict[str, ast.AST] = {}
        if isinstance(p_cls, ast.ClassDef):
            cls_m = {s.name: s for s in p_cls.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}

        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            if isinstance(sub.func, ast.Name):
                fn = sub.func.id
                if fn in mfuncs:
                    _scan_cross_module(mrel, mfuncs[fn], f"helper:{fn}", depth + 1, visited)
                elif fn in imap:
                    trel, orig = imap[fn]
                    ttree, _ = parsed_py_cache[trel]
                    for ts in ttree.body:
                        if isinstance(ts, (ast.FunctionDef, ast.AsyncFunctionDef)) and ts.name == orig:
                            _scan_cross_module(trel, ts, f"imp:{orig}", depth + 1, visited)
                            break
            elif isinstance(sub.func, ast.Attribute) and isinstance(sub.func.value, ast.Name) and sub.func.value.id in ("self", "cls"):
                mn = sub.func.attr
                if mn in cls_m:
                    _scan_cross_module(mrel, cls_m[mn], f"self.{mn}", depth + 1, visited)

    if consumed != target_set and exports_raw_row:
        short_name = symbol.split(".")[-1]
        is_generic_name = short_name in ("get", "values", "items", "keys", "update", "delete", "create", "save", "append")
        visited_cm: Set[Tuple[str, int]] = set()
        for caller_rel, caller_fn in caller_index.get(short_name, []):
            if caller_rel == rel_path and caller_fn is fn_node:
                continue
            if is_generic_name:
                src_txt = common.read_source(caller_rel)
                cls_name = cls_node.name if cls_node is not None else ""
                mod_stem = os.path.splitext(os.path.basename(rel_path))[0]
                if cls_name not in src_txt and mod_stem not in src_txt:
                    continue
            _scan_cross_module(caller_rel, caller_fn, f"caller:{short_name}", 0, visited_cm)
            # Also follow callers of wrapper functions (both bare calls like `require_scenario_header` and method calls!)
            if isinstance(caller_fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and consumed != target_set:
                wname = caller_fn.name
                if wname not in ("get", "values", "items", "keys", "update", "delete", "create", "save"):
                    for c2_rel, c2_fn in caller_index.get(wname, []):
                        _scan_cross_module(c2_rel, c2_fn, f"caller2:{wname}", 1, visited_cm)

    consumed_list = sorted(consumed)
    unused_list = sorted(target_set - consumed)
    if not unused_list:
        return consumed_list, unused_list, evidence, "all_consumed"

    is_indirect, indirect_reasons = _detect_indirect_or_whole_row_escape(
        fn_node, return_kind, rel_path, symbol, cls_node, parsed_py_cache, caller_index
    )
    if is_indirect:
        evidence.extend(indirect_reasons[:6])
        return consumed_list, unused_list, evidence, "unknown_indirect_consumption"

    return consumed_list, unused_list, evidence, "confirmed_unused"


# ==============================================================================
# 9. SELECT Projection & 3-State Column Nullability Lineage + Strict Return Kind
# ==============================================================================

def _split_top_level(tokens: List[Tuple[str, str]], sep_pred) -> List[List[Tuple[str, str]]]:
    parts: List[List[Tuple[str, str]]] = []
    cur: List[Tuple[str, str]] = []
    depth = 0
    for tok in tokens:
        if tok == ("PUNCT", "("):
            depth += 1
            cur.append(tok)
        elif tok == ("PUNCT", ")"):
            depth = max(0, depth - 1)
            cur.append(tok)
        elif depth == 0 and sep_pred(tok):
            parts.append(cur)
            cur = []
        else:
            cur.append(tok)
    parts.append(cur)
    return parts


def _strip_outer_parens(tokens: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    toks = list(tokens)
    while len(toks) >= 2 and toks[0] == ("PUNCT", "(") and toks[-1] == ("PUNCT", ")"):
        depth = 0
        wraps = True
        for idx, t in enumerate(toks):
            if t == ("PUNCT", "("):
                depth += 1
            elif t == ("PUNCT", ")"):
                depth -= 1
                if depth == 0 and idx < len(toks) - 1:
                    wraps = False
                    break
        if wraps and depth == 0:
            toks = toks[1:-1]
        else:
            break
    return toks


def _find_top_level_kw(tokens: List[Tuple[str, str]], kws: Set[str], start: int = 0) -> int:
    depth = 0
    for i in range(start, len(tokens)):
        t = tokens[i]
        if t == ("PUNCT", "("):
            depth += 1
        elif t == ("PUNCT", ")"):
            depth = max(0, depth - 1)
        elif depth == 0 and t[0] == "WORD" and t[1].upper() in kws:
            return i
    return -1


def _strip_projection_alias(item_toks: List[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    depth = 0
    for i in range(len(item_toks) - 1, -1, -1):
        t = item_toks[i]
        if t == ("PUNCT", ")"):
            depth += 1
        elif t == ("PUNCT", "("):
            depth = max(0, depth - 1)
        elif depth == 0 and t[0] == "WORD" and t[1].upper() == "AS":
            if i + 1 == len(item_toks) - 1 and item_toks[i + 1][0] in ("WORD", "DIDENT"):
                return item_toks[:i], _unquote_ident(item_toks[i + 1])
            break
    if len(item_toks) >= 2 and item_toks[-1][0] in ("WORD", "DIDENT"):
        last_u = item_toks[-1][1].upper()
        prev = item_toks[-2]
        if last_u not in SQL_KEYWORDS and (
            prev == ("PUNCT", ")")
            or prev[0] in ("WORD", "DIDENT", "NUM", "STR")
            and not (prev[0] == "WORD" and prev[1].upper() in ("AS", "AND", "OR", "NOT", "IS", "IN", "ELSE", "THEN", "WHEN", "CASE", "DISTINCT"))
        ):
            if prev[0] == "WORD" and prev[1].upper() == "END":
                return item_toks[:-1], _unquote_ident(item_toks[-1])
            if prev not in (("PUNCT", "."), ("PUNCT", "+"), ("PUNCT", "-")):
                return item_toks[:-1], _unquote_ident(item_toks[-1])
    return item_toks, None


def _tokens_contain_top_level_agg(tokens: List[Tuple[str, str]]) -> bool:
    agg_names = {"COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL", "GROUP_CONCAT"}
    subq_depth = 0
    paren_stack: List[bool] = []
    for i, tok in enumerate(tokens):
        if tok == ("PUNCT", "("):
            is_subq = (i + 1 < len(tokens) and tokens[i + 1][0] == "WORD" and tokens[i + 1][1].upper() in ("SELECT", "WITH"))
            paren_stack.append(is_subq)
            if is_subq:
                subq_depth += 1
        elif tok == ("PUNCT", ")"):
            if paren_stack:
                was_subq = paren_stack.pop()
                if was_subq:
                    subq_depth = max(0, subq_depth - 1)
        elif subq_depth == 0 and tok[0] == "WORD" and tok[1].upper() in agg_names:
            if i + 1 < len(tokens) and tokens[i + 1] == ("PUNCT", "("):
                return True
    return False


def _expr_nullability(
    expr_toks: List[Tuple[str, str]],
    alias_tables: Dict[str, Dict[str, Any]],
    nullable_aliases: Set[str],
    is_ungrouped_agg: bool,
) -> Tuple[bool, Optional[str], Optional[str], str]:
    toks = _strip_outer_parens(expr_toks)
    while len(toks) >= 2 and toks[0] == ("PUNCT", "+"):
        toks = _strip_outer_parens(toks[1:])
    if not toks:
        return False, None, None, "empty_expr"

    if len(toks) == 1:
        k, txt = toks[0]
        if k in ("STR", "NUM"):
            return True, None, None, "nonnull_literal"
        if k == "WORD":
            u = txt.upper()
            if u == "NULL":
                return False, None, None, "null_literal"
            if u in ("CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME", "TRUE", "FALSE"):
                return True, None, None, "nonnull_sql_const"
        if k in ("WORD", "DIDENT"):
            col_name = _unquote_ident(toks[0])
            if is_ungrouped_agg:
                return False, None, col_name, "ungrouped_agg_bare_col"
            matches = [(al, tmeta) for al, tmeta in alias_tables.items() if col_name in tmeta["ordered_cols"]]
            if len(matches) == 1:
                al, tmeta = matches[0]
                if al in nullable_aliases:
                    return False, tmeta["name"], col_name, "left_join_nullable_col"
                if col_name in tmeta["notnull_cols"]:
                    return True, tmeta["name"], col_name, "schema_notnull_col"
                return False, tmeta["name"], col_name, "schema_nullable_col"
            elif len(matches) > 1:
                real_tbls = {tm["name"] for _, tm in matches}
                if len(real_tbls) == 1:
                    al, tmeta = matches[0]
                    if all(a not in nullable_aliases for a, _ in matches) and col_name in tmeta["notnull_cols"]:
                        return True, tmeta["name"], col_name, "schema_notnull_col"
                return False, None, col_name, "ambiguous_bare_col"
            return False, None, col_name, "unresolved_bare_col"

    if len(toks) == 3 and toks[1] == ("PUNCT", ".") and toks[0][0] in ("WORD", "DIDENT") and toks[2][0] in ("WORD", "DIDENT"):
        al = _unquote_ident(toks[0])
        col_name = _unquote_ident(toks[2])
        tmeta = alias_tables.get(al)
        if tmeta is None:
            return False, None, col_name, f"unknown_alias:{al}"
        if is_ungrouped_agg:
            return False, tmeta["name"], col_name, "ungrouped_agg_col"
        if al in nullable_aliases:
            return False, tmeta["name"], col_name, f"left_join_nullable:{al}"
        if col_name in tmeta["notnull_cols"]:
            return True, tmeta["name"], col_name, "schema_notnull_col"
        return False, tmeta["name"], col_name, "schema_nullable_col"

    if toks[0][0] == "WORD" and toks[0][1].upper() in ("SELECT", "WITH"):
        return False, None, None, "scalar_subquery"

    if len(toks) >= 3 and toks[0][0] == "WORD" and toks[1] == ("PUNCT", "(") and toks[-1] == ("PUNCT", ")"):
        depth = 0
        closes_at_end = True
        for i in range(1, len(toks)):
            if toks[i] == ("PUNCT", "("):
                depth += 1
            elif toks[i] == ("PUNCT", ")"):
                depth -= 1
                if depth == 0 and i < len(toks) - 1:
                    closes_at_end = False
                    break
        if closes_at_end and depth == 0:
            fn_u = toks[0][1].upper()
            inner = toks[2:-1]
            if fn_u == "COUNT":
                return True, None, None, "count_nonnull"
            if fn_u == "TOTAL":
                return True, None, None, "total_nonnull"
            if fn_u in ("SUM", "MIN", "MAX", "AVG", "GROUP_CONCAT"):
                return False, None, None, f"agg_nullable:{fn_u}"
            if fn_u in ("COALESCE", "IFNULL"):
                args = _split_top_level(inner, lambda t: t == ("PUNCT", ","))
                for a in args:
                    nn, st, sc, rsn = _expr_nullability(a, alias_tables, nullable_aliases, is_ungrouped_agg)
                    if nn:
                        return True, st, sc, f"coalesce_nonnull({rsn})"
                return False, None, None, "coalesce_all_nullable"
            if fn_u == "CAST":
                as_idx = _find_top_level_kw(inner, {"AS"})
                if as_idx > 0:
                    nn, st, sc, rsn = _expr_nullability(inner[:as_idx], alias_tables, nullable_aliases, is_ungrouped_agg)
                    return nn, st, sc, f"cast({rsn})"

    if toks[0][0] == "WORD" and toks[0][1].upper() == "CASE" and toks[-1][0] == "WORD" and toks[-1][1].upper() == "END":
        inner = toks[1:-1]
        then_exprs: List[List[Tuple[str, str]]] = []
        else_expr: Optional[List[Tuple[str, str]]] = None
        depth = 0
        mode = "SEEK"
        buf: List[Tuple[str, str]] = []
        for t in inner:
            if t == ("PUNCT", "("):
                depth += 1
                buf.append(t)
                continue
            if t == ("PUNCT", ")"):
                depth = max(0, depth - 1)
                buf.append(t)
                continue
            if depth == 0 and t[0] == "WORD":
                u = t[1].upper()
                if u == "CASE":
                    depth += 1
                    buf.append(t)
                    continue
                if u == "END" and depth > 0:
                    depth -= 1
                    buf.append(t)
                    continue
                if u == "THEN":
                    mode = "THEN"
                    buf = []
                    continue
                if u == "WHEN":
                    if mode == "THEN":
                        then_exprs.append(buf)
                    mode = "WHEN"
                    buf = []
                    continue
                if u == "ELSE":
                    if mode == "THEN":
                        then_exprs.append(buf)
                    mode = "ELSE"
                    buf = []
                    continue
            buf.append(t)
        if mode == "ELSE":
            else_expr = buf
        elif mode == "THEN":
            then_exprs.append(buf)
        if else_expr is not None and then_exprs:
            all_branches = then_exprs + [else_expr]
            if all(_expr_nullability(b, alias_tables, nullable_aliases, is_ungrouped_agg)[0] for b in all_branches):
                return True, None, None, "case_all_branches_nonnull"
        return False, None, None, "case_nullable_or_no_else"

    return False, None, None, "complex_expr_conservative"


def _analyze_select_tokens(
    tokens: List[Tuple[str, str]],
    tables: Dict[str, Dict[str, Any]],
    cte_tables: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    env_tables: Dict[str, Dict[str, Any]] = dict(tables)
    if cte_tables:
        env_tables.update(cte_tables)

    idx = 0
    if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "WITH":
        idx += 1
        if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "RECURSIVE":
            idx += 1
        while idx < len(tokens):
            if tokens[idx][0] not in ("WORD", "DIDENT"):
                break
            cte_name = _unquote_ident(tokens[idx])
            idx += 1
            cte_explicit_cols: Optional[List[str]] = None
            if idx < len(tokens) and tokens[idx] == ("PUNCT", "("):
                depth = 1
                j = idx + 1
                col_toks = []
                while j < len(tokens) and depth > 0:
                    if tokens[j] == ("PUNCT", "("):
                        depth += 1
                    elif tokens[j] == ("PUNCT", ")"):
                        depth -= 1
                    else:
                        col_toks.append(tokens[j])
                    j += 1
                cte_explicit_cols = [_unquote_ident(t) for t in col_toks if t[0] in ("WORD", "DIDENT")]
                idx = j
            if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "AS":
                idx += 1
            if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "NOT":
                idx += 1
            if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "MATERIALIZED":
                idx += 1
            if idx < len(tokens) and tokens[idx] == ("PUNCT", "("):
                depth = 1
                j = idx + 1
                while j < len(tokens) and depth > 0:
                    if tokens[j] == ("PUNCT", "("):
                        depth += 1
                    elif tokens[j] == ("PUNCT", ")"):
                        depth -= 1
                    j += 1
                body_toks = tokens[idx + 1:j - 1]
                idx = j
                cte_res = _analyze_select_tokens(body_toks, tables, env_tables)
                cte_cols = cte_explicit_cols or [c["name"] for c in cte_res["cols"]]
                cte_nn = set()
                for c_idx, c_info in enumerate(cte_res["cols"]):
                    cname = cte_cols[c_idx] if c_idx < len(cte_cols) else c_info["name"]
                    if c_info["nonnull"]:
                        cte_nn.add(cname)
                env_tables[cte_name] = {
                    "name": cte_name,
                    "ordered_cols": cte_cols,
                    "notnull_cols": sorted(cte_nn),
                }
            if idx < len(tokens) and tokens[idx] == ("PUNCT", ","):
                idx += 1
                continue
            break

    rem = tokens[idx:]
    compound_parts: List[List[Tuple[str, str]]] = []
    cur_part: List[Tuple[str, str]] = []
    depth = 0
    i = 0
    while i < len(rem):
        t = rem[i]
        if t == ("PUNCT", "("):
            depth += 1
            cur_part.append(t)
        elif t == ("PUNCT", ")"):
            depth = max(0, depth - 1)
            cur_part.append(t)
        elif depth == 0 and t[0] == "WORD" and t[1].upper() in ("UNION", "INTERSECT", "EXCEPT"):
            compound_parts.append(cur_part)
            cur_part = []
            if i + 1 < len(rem) and rem[i + 1][0] == "WORD" and rem[i + 1][1].upper() == "ALL":
                i += 1
        else:
            cur_part.append(t)
        i += 1
    compound_parts.append(cur_part)

    if len(compound_parts) > 1:
        branch_results = [_analyze_select_tokens(p, tables, env_tables) for p in compound_parts if p]
        if not branch_results:
            return {"cols": [], "is_ungrouped_agg": False}
        base_cols = copy.deepcopy(branch_results[0]["cols"])
        for c_idx in range(len(base_cols)):
            if not all(c_idx < len(br["cols"]) and br["cols"][c_idx]["nonnull"] for br in branch_results):
                base_cols[c_idx]["nonnull"] = False
                base_cols[c_idx]["reason"] = "compound_union_nullable"
        return {"cols": base_cols, "is_ungrouped_agg": False}

    sel_toks = compound_parts[0]
    if not sel_toks or not (sel_toks[0][0] == "WORD" and sel_toks[0][1].upper() == "SELECT"):
        return {"cols": [], "is_ungrouped_agg": False}

    p_start = 1
    if p_start < len(sel_toks) and sel_toks[p_start][0] == "WORD" and sel_toks[p_start][1].upper() in ("DISTINCT", "ALL"):
        p_start += 1

    from_idx = _find_top_level_kw(sel_toks, {"FROM"}, p_start)
    end_proj = from_idx if from_idx != -1 else _find_top_level_kw(sel_toks, {"WHERE", "GROUP", "ORDER", "LIMIT", "HAVING", "WINDOW"}, p_start)
    if end_proj == -1:
        end_proj = len(sel_toks)
    proj_toks = sel_toks[p_start:end_proj]

    alias_tables: Dict[str, Dict[str, Any]] = {}
    ordered_from_aliases: List[str] = []
    nullable_aliases: Set[str] = set()

    if from_idx != -1:
        from_end = _find_top_level_kw(sel_toks, {"WHERE", "GROUP", "ORDER", "LIMIT", "HAVING", "WINDOW"}, from_idx + 1)
        if from_end == -1:
            from_end = len(sel_toks)
        ftoks = sel_toks[from_idx + 1:from_end]
        j = 0
        pending_left = False
        expect_table = True
        while j < len(ftoks):
            t = ftoks[j]
            if t[0] == "WORD":
                u = t[1].upper()
                if u == "LEFT":
                    pending_left = True
                    j += 1
                    continue
                if u in ("OUTER", "INNER", "CROSS", "NATURAL", "FULL", "RIGHT"):
                    j += 1
                    continue
                if u == "JOIN":
                    expect_table = True
                    j += 1
                    continue
                if u == "INDEXED":
                    # Skip `INDEXED BY idx_name`
                    j += 3
                    continue
                if u in ("ON", "USING"):
                    expect_table = False
                    depth = 0
                    j += 1
                    while j < len(ftoks):
                        if ftoks[j] == ("PUNCT", "("):
                            depth += 1
                        elif ftoks[j] == ("PUNCT", ")"):
                            depth = max(0, depth - 1)
                        elif depth == 0 and (
                            ftoks[j] == ("PUNCT", ",")
                            or (ftoks[j][0] == "WORD" and ftoks[j][1].upper() in ("LEFT", "INNER", "CROSS", "JOIN", "RIGHT", "FULL", "NATURAL"))
                        ):
                            break
                        j += 1
                    continue
            if t == ("PUNCT", ","):
                pending_left = False
                expect_table = True
                j += 1
                continue

            if expect_table:
                tmeta: Optional[Dict[str, Any]] = None
                tbl_key: Optional[str] = None
                if t == ("PUNCT", "("):
                    depth = 1
                    k = j + 1
                    while k < len(ftoks) and depth > 0:
                        if ftoks[k] == ("PUNCT", "("):
                            depth += 1
                        elif ftoks[k] == ("PUNCT", ")"):
                            depth -= 1
                        k += 1
                    sub_toks = ftoks[j + 1:k - 1]
                    j = k
                    sub_res = _analyze_select_tokens(sub_toks, tables, env_tables)
                    tmeta = {
                        "name": "<subquery>",
                        "ordered_cols": [c["name"] for c in sub_res["cols"]],
                        "notnull_cols": [c["name"] for c in sub_res["cols"] if c["nonnull"]],
                    }
                    tbl_key = "<subquery>"
                elif t[0] in ("WORD", "DIDENT"):
                    tname = _unquote_ident(t)
                    j += 1
                    if j < len(ftoks) and ftoks[j] == ("PUNCT", "("):
                        depth = 1
                        j += 1
                        while j < len(ftoks) and depth > 0:
                            if ftoks[j] == ("PUNCT", "("):
                                depth += 1
                            elif ftoks[j] == ("PUNCT", ")"):
                                depth -= 1
                            j += 1
                        tmeta = {
                            "name": tname,
                            "ordered_cols": ["key", "value", "type", "atom", "id", "parent", "fullkey", "path"],
                            "notnull_cols": [],
                        }
                        tbl_key = tname
                    else:
                        tmeta = env_tables.get(tname)
                        tbl_key = tname

                alias_name: Optional[str] = None
                if j < len(ftoks) and ftoks[j][0] == "WORD" and ftoks[j][1].upper() == "AS":
                    j += 1
                    if j < len(ftoks) and ftoks[j][0] in ("WORD", "DIDENT"):
                        alias_name = _unquote_ident(ftoks[j])
                        j += 1
                elif j < len(ftoks) and ftoks[j][0] in ("WORD", "DIDENT") and ftoks[j][1].upper() not in SQL_KEYWORDS:
                    alias_name = _unquote_ident(ftoks[j])
                    j += 1

                if tmeta is not None:
                    eff_alias = alias_name or tbl_key or "<anon>"
                    alias_tables[eff_alias] = tmeta
                    ordered_from_aliases.append(eff_alias)
                    if tbl_key and tbl_key not in alias_tables and tbl_key != "<subquery>":
                        alias_tables[tbl_key] = tmeta
                    if pending_left:
                        nullable_aliases.add(eff_alias)
                        if tbl_key and tbl_key != "<subquery>" and tbl_key == eff_alias:
                            nullable_aliases.add(tbl_key)
                pending_left = False
                expect_table = False
                continue

            j += 1

    has_group_by = _find_top_level_kw(sel_toks, {"GROUP"}, from_idx if from_idx != -1 else p_start) != -1
    has_top_agg = _tokens_contain_top_level_agg(proj_toks)
    is_ungrouped_agg = has_top_agg and not has_group_by

    proj_items = _split_top_level(proj_toks, lambda t: t == ("PUNCT", ","))
    cols_out: List[Dict[str, Any]] = []

    for item in proj_items:
        if not item:
            continue
        if len(item) == 1 and item[0] == ("PUNCT", "*"):
            for al in ordered_from_aliases:
                tmeta = alias_tables[al]
                is_left = al in nullable_aliases
                for cname in tmeta["ordered_cols"]:
                    nn = (not is_left) and (not is_ungrouped_agg) and (cname in tmeta["notnull_cols"])
                    cols_out.append({
                        "name": cname,
                        "nonnull": nn,
                        "source_table": tmeta["name"],
                        "source_col": cname,
                        "reason": "left_join_star" if is_left else ("schema_notnull_star" if nn else "schema_nullable_star"),
                    })
            continue
        if len(item) == 3 and item[1] == ("PUNCT", ".") and item[2] == ("PUNCT", "*") and item[0][0] in ("WORD", "DIDENT"):
            al = _unquote_ident(item[0])
            tmeta = alias_tables.get(al)
            if tmeta is not None:
                is_left = al in nullable_aliases
                for cname in tmeta["ordered_cols"]:
                    nn = (not is_left) and (not is_ungrouped_agg) and (cname in tmeta["notnull_cols"])
                    cols_out.append({
                        "name": cname,
                        "nonnull": nn,
                        "source_table": tmeta["name"],
                        "source_col": cname,
                        "reason": "left_join_alias_star" if is_left else ("schema_notnull_alias_star" if nn else "schema_nullable_alias_star"),
                    })
            continue

        expr_toks, exp_alias = _strip_projection_alias(item)
        nn, st, sc, rsn = _expr_nullability(expr_toks, alias_tables, nullable_aliases, is_ungrouped_agg)
        name_hint = exp_alias or sc or "".join(t[1] for t in expr_toks[:3])
        cols_out.append({
            "name": name_hint,
            "nonnull": nn,
            "source_table": st,
            "source_col": sc,
            "reason": rsn,
        })

    return {"cols": cols_out, "is_ungrouped_agg": is_ungrouped_agg}


def _analyze_select_shape_and_nullability(
    conn: sqlite3.Connection,
    sql: str,
    tables: Dict[str, Dict[str, Any]],
    alias_to_table: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    head = _strip_sql_leading_comments(sql).upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        return None
    if head.startswith("WITH") and re.search(r"\)\s*(?:INSERT|UPDATE|DELETE)\b", head):
        return None

    cur, _params, err = _execute_with_auto_bind(conn, sql, tables, alias_to_table)
    if cur is None or err is not None or not cur.description:
        return None
    must_keys = [str(d[0]) for d in cur.description]

    tokens = _scan_sql_tokens(sql)
    parsed = _analyze_select_tokens(tokens, tables)
    parsed_cols = parsed["cols"]

    column_lineage: Dict[str, Dict[str, Any]] = {}
    nonnull_keys: List[str] = []
    nullable_keys: List[str] = []

    if len(parsed_cols) == len(must_keys):
        for out_key, info in zip(must_keys, parsed_cols):
            column_lineage[out_key] = {
                "source_table": info["source_table"],
                "source_col": info["source_col"],
                "nonnull": bool(info["nonnull"]),
                "reason": info["reason"],
            }
            if info["nonnull"]:
                nonnull_keys.append(out_key)
            else:
                nullable_keys.append(out_key)
    else:
        by_name = {c["name"]: c for c in parsed_cols}
        for out_key in must_keys:
            info = by_name.get(out_key)
            if info is not None:
                column_lineage[out_key] = {
                    "source_table": info["source_table"],
                    "source_col": info["source_col"],
                    "nonnull": bool(info["nonnull"]),
                    "reason": info["reason"],
                }
                if info["nonnull"]:
                    nonnull_keys.append(out_key)
                else:
                    nullable_keys.append(out_key)
            else:
                column_lineage[out_key] = {
                    "source_table": None,
                    "source_col": None,
                    "nonnull": False,
                    "reason": "col_count_mismatch_conservative",
                }
                nullable_keys.append(out_key)

    return {
        "must_keys": must_keys,
        "nonnull_keys": nonnull_keys,
        "nullable_keys": nullable_keys,
        "is_ungrouped_agg": bool(parsed["is_ungrouped_agg"]),
        "column_lineage": column_lineage,
    }


def _effective_fetch_kind(call_node: ast.Call, method_name: str) -> str:
    """Resolve `self.conn.execute(...).fetchone()` -> `fetchone`, `.fetchall()` -> `fetchall`."""
    if method_name in ("fetchone", "fetchall", "iter_rows", "fetchvalue"):
        return method_name
    parent = getattr(call_node, "_parent", None)
    if isinstance(parent, ast.Attribute) and parent.attr in ("fetchone", "fetchall"):
        gcall = getattr(parent, "_parent", None)
        if isinstance(gcall, ast.Call) and gcall.func is parent:
            return parent.attr
    return method_name


def _is_unaltered_row_comp_elt(elt: ast.AST, target: ast.AST) -> bool:
    """True ONLY for `[row for row in ...]` or `[dict(row) for row in ...]` (NEVER tuple unpacking or transforms!)."""
    if not isinstance(target, ast.Name):
        return False
    tname = target.id
    if isinstance(elt, ast.Name) and elt.id == tname:
        return True
    if (
        isinstance(elt, ast.Call)
        and isinstance(elt.func, ast.Name)
        and elt.func.id == "dict"
        and len(elt.args) == 1
        and not elt.keywords
        and isinstance(elt.args[0], ast.Name)
        and elt.args[0].id == tname
    ):
        return True
    return False


def _classify_method_return_kind_strict(fn_node: Optional[ast.AST], call_node: ast.Call, method_name: str) -> str:
    """
    V5 STRICT return-kind classifier (fixes V4 M2 `side_batch_labels()` bug!):
    ONLY marks `direct_row` / `direct_rows` / `direct_value` when the enclosing method's return
    expression is PROVABLY a direct unaltered return of the SQL row(s)/value.
    List/generator comprehensions that unpack tuples like `[(a, b) for a, b in self.conn.execute(...)]`
    MUST be classified as `transformed_or_local`!
    """
    if fn_node is None:
        return "transformed_or_local"

    parent = getattr(call_node, "_parent", None)

    # 1. Direct `return self.fetchone(...)` / `return self.fetchall(...)` / `return self.iter_rows(...)` / `return self.fetchvalue(...)`
    if isinstance(parent, ast.Return):
        if method_name == "fetchone":
            return "direct_row"
        if method_name in ("fetchall", "iter_rows"):
            return "direct_rows"
        if method_name == "fetchvalue":
            return "direct_value"
        return "transformed_or_local"

    # 2. Direct `return self.conn.execute(...).fetchone()` / `.fetchall()` (NOT `.fetchone()[0]`!)
    if isinstance(parent, ast.Attribute) and parent.attr in ("fetchone", "fetchall"):
        gcall = getattr(parent, "_parent", None)
        if isinstance(gcall, ast.Call) and gcall.func is parent:
            ggp = getattr(gcall, "_parent", None)
            if isinstance(ggp, ast.Return):
                return "direct_row" if parent.attr == "fetchone" else "direct_rows"
            # `row = self.conn.execute(...).fetchone(); return dict(row) if row else None`
            if isinstance(ggp, ast.Assign) and len(ggp.targets) == 1 and isinstance(ggp.targets[0], ast.Name):
                return _check_assigned_var_direct_return(fn_node, ggp.targets[0].id, parent.attr)
            # `return [dict(r) for r in self.conn.execute(...).fetchall()]`
            if isinstance(ggp, ast.comprehension):
                comp = getattr(ggp, "_parent", None)
                comp_parent = getattr(comp, "_parent", None) if comp is not None else None
                if (
                    isinstance(comp, ast.ListComp)
                    and len(comp.generators) == 1
                    and not comp.generators[0].ifs
                    and isinstance(comp_parent, ast.Return)
                    and _is_unaltered_row_comp_elt(comp.elt, ggp.target)
                ):
                    return "direct_rows"
            return "transformed_or_local"

    # 3. `return [dict(r) for r in self.conn.execute(...)]` ONLY if elt is literally `r` or `dict(r)`!
    if isinstance(parent, ast.comprehension):
        gp = getattr(parent, "_parent", None)
        ggp = getattr(gp, "_parent", None) if gp is not None else None
        if (
            isinstance(gp, ast.ListComp)
            and len(gp.generators) == 1
            and not gp.generators[0].ifs
            and isinstance(ggp, ast.Return)
            and _is_unaltered_row_comp_elt(gp.elt, parent.target)
        ):
            return "direct_rows"
        return "transformed_or_local"

    # 4. `row = self.fetchone(...); return row` (or `return dict(row) if row else None`)
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
        return _check_assigned_var_direct_return(fn_node, parent.targets[0].id, method_name)

    return "transformed_or_local"


def _check_assigned_var_direct_return(fn_node: ast.AST, vname: str, eff_method: str) -> str:
    """Verify assigned variable is returned directly without mutation or field transformation."""
    # Reject if vname is mutated/subscript-assigned anywhere in fn_node
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Subscript) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            if isinstance(sub.value, ast.Name) and sub.value.id == vname:
                return "transformed_or_local"
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
            if isinstance(sub.func.value, ast.Name) and sub.func.value.id == vname:
                if sub.func.attr in ("update", "pop", "setdefault", "append", "extend", "clear"):
                    return "transformed_or_local"

    matched_return = False
    for sub in ast.walk(fn_node):
        if not isinstance(sub, ast.Return) or sub.value is None:
            continue
        rv = sub.value
        # `return row`
        if isinstance(rv, ast.Name) and rv.id == vname:
            matched_return = True
            continue
        # `return None` or `return []` early guard
        if isinstance(rv, ast.Constant) and rv.value is None:
            continue
        if isinstance(rv, ast.List) and not rv.elts:
            continue
        # `return dict(row) if row else None` or `return dict(row) if row is not None else None`
        if isinstance(rv, ast.IfExp):
            body_ok = (
                (isinstance(rv.body, ast.Name) and rv.body.id == vname)
                or (
                    isinstance(rv.body, ast.Call)
                    and isinstance(rv.body.func, ast.Name)
                    and rv.body.func.id == "dict"
                    and len(rv.body.args) == 1
                    and isinstance(rv.body.args[0], ast.Name)
                    and rv.body.args[0].id == vname
                )
            )
            else_ok = isinstance(rv.orelse, ast.Constant) and rv.orelse.value is None
            if body_ok and else_ok:
                matched_return = True
                continue
        # Any other return expression (e.g. `return row["x"]`, `return transform(row)`) disqualifies direct return!
        return "transformed_or_local"

    if not matched_return:
        return "transformed_or_local"
    if eff_method == "fetchone":
        return "direct_row"
    if eff_method in ("fetchall", "iter_rows"):
        return "direct_rows"
    if eff_method == "fetchvalue":
        return "direct_value"
    return "transformed_or_local"


# ==============================================================================
# 10. FK Missing Child Index Gate (`v5_fk_missing_child_index`)
# ==============================================================================

_SCHEMA_NOTNULL_CACHE: Optional[Dict[str, Dict[str, bool]]] = None


def _get_schema_col_notnull_map() -> Dict[str, Dict[str, bool]]:
    """Lazily load real schema table -> {col_lower: notnull_bool} on SQLite 3.35.5 :memory:."""
    global _SCHEMA_NOTNULL_CACHE
    if _SCHEMA_NOTNULL_CACHE is not None:
        return _SCHEMA_NOTNULL_CACHE
    result: Dict[str, Dict[str, bool]] = {}
    try:
        mem = sqlite3.connect(":memory:")
        configure_connection(mem)
        for source in DDL_SOURCES:
            for _name, ddl in source().items():
                mem.executescript(ddl)
        tbls = [
            r[0] for r in mem.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for t in tbls:
            cmap: Dict[str, bool] = {}
            for row in mem.execute(f'PRAGMA table_info("{t}")').fetchall():
                cmap[str(row[1]).lower()] = bool(row[3])
            result[t.lower()] = cmap
        mem.close()
    except Exception:
        pass
    _SCHEMA_NOTNULL_CACHE = result
    return result


def _parse_partial_index_ddl(idx_sql: str) -> Optional[Tuple[str, str, List[str], str]]:
    """Parse `CREATE [UNIQUE] INDEX [IF NOT EXISTS] <idx_name> ON <table>(<cols>) WHERE <pred>`."""
    m = re.match(
        r'\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?'
        r'"?([A-Za-z_][A-Za-z0-9_]*)"?\s+ON\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\s*\(([^)]+)\)\s+WHERE\s+(.+?)\s*;?\s*$',
        idx_sql,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    idx_name, tbl_name, raw_cols, where_pred = m.group(1), m.group(2), m.group(3), m.group(4)
    cols: List[str] = []
    for part in raw_cols.split(","):
        p = part.strip()
        cm = re.match(r'^"?([A-Za-z_][A-Za-z0-9_]*)"?', p)
        if not cm:
            return None
        cols.append(cm.group(1))
    return idx_name, tbl_name, cols, where_pred


def _verify_partial_index_eqp_on_conn(
    conn: sqlite3.Connection,
    child_table: str,
    ref_table: str,
    from_cols: Sequence[str],
    to_cols: Sequence[str],
    idx_name: str,
) -> Tuple[bool, Dict[str, Any]]:
    """Prove via actual SQLite 3.35.5 `EXPLAIN QUERY PLAN` whether SQLite uses `idx_name`
    (with `SEARCH`, NEVER `SCAN`) for BOTH:
      1. Real lookup query `SELECT 1 FROM child_table WHERE c1=? [AND ...]`
      2. Parent table `DELETE FROM ref_table WHERE p1=? [AND ...]` (with `PRAGMA foreign_keys = ON`)
    """
    where_child = " AND ".join(f'"{c}"=?' for c in from_cols)
    where_parent = " AND ".join(f'"{c}"=?' for c in to_cols)
    child_params = tuple("v" for _ in from_cols)
    parent_params = tuple("v" for _ in to_cols)

    prev_fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        lookup_sql = f'EXPLAIN QUERY PLAN SELECT 1 FROM "{child_table}" WHERE {where_child}'
        lookup_lines = [str(r[-1]) for r in conn.execute(lookup_sql, child_params).fetchall()]

        delete_sql = f'EXPLAIN QUERY PLAN DELETE FROM "{ref_table}" WHERE {where_parent}'
        delete_lines = [str(r[-1]) for r in conn.execute(delete_sql, parent_params).fetchall()]
    except sqlite3.Error as exc:
        return False, {"error": str(exc), "lookup_eqp": [], "delete_eqp": []}
    finally:
        conn.execute(f"PRAGMA foreign_keys = {'ON' if prev_fk else 'OFF'}")

    scan_child_re = re.compile(rf'\bSCAN\s+(?:TABLE\s+)?{re.escape(child_table)}\b', re.IGNORECASE)
    search_idx_re = re.compile(
        rf'\bSEARCH\s+(?:TABLE\s+)?{re.escape(child_table)}\b.*\bUSING\s+(?:COVERING\s+)?INDEX\s+{re.escape(idx_name)}\b',
        re.IGNORECASE,
    )
    search_any_idx_re = re.compile(
        rf'\bSEARCH\s+(?:TABLE\s+)?{re.escape(child_table)}\b.*\bUSING\s+(?:COVERING\s+)?INDEX\b',
        re.IGNORECASE,
    )

    lookup_has_scan = any(scan_child_re.search(ln) for ln in lookup_lines)
    lookup_uses_idx = any(search_idx_re.search(ln) for ln in lookup_lines)

    delete_has_scan = any(scan_child_re.search(ln) for ln in delete_lines)
    delete_mentions_child = any(
        re.search(rf'\b(?:SEARCH|SCAN)\s+(?:TABLE\s+)?{re.escape(child_table)}\b', ln, re.IGNORECASE)
        for ln in delete_lines
    )
    delete_uses_idx = (not delete_mentions_child) or any(
        search_idx_re.search(ln) or search_any_idx_re.search(ln) for ln in delete_lines
    )

    usable = (not lookup_has_scan) and lookup_uses_idx and (not delete_has_scan) and delete_uses_idx
    return usable, {
        "lookup_eqp": lookup_lines,
        "delete_eqp": delete_lines,
        "lookup_uses_idx": lookup_uses_idx,
        "lookup_has_scan": lookup_has_scan,
        "delete_has_scan": delete_has_scan,
        "delete_uses_idx": delete_uses_idx,
    }


def _is_sqlite_fk_usable_partial_index(
    idx: Dict[str, Any],
    from_cols: Sequence[str],
    *,
    conn: Optional[sqlite3.Connection] = None,
    child_table: Optional[str] = None,
    ref_table: Optional[str] = None,
    to_cols: Optional[Sequence[str]] = None,
    col_notnull: Optional[Dict[str, bool]] = None,
) -> bool:
    """Return True iff `idx` is a partial index whose leading prefix matches `from_cols` AND
    SQLite 3.35.5 `EXPLAIN QUERY PLAN` PROVES it is actually used (`SEARCH`, without `SCAN`)
    for both child-table lookup (`WHERE fk_col = ?`) and parent-table `DELETE`!
    Notably rejects `WHERE col IS NOT NULL` partial indexes on `NOT NULL` columns (e.g.
    `WorkbenchCalibrationAdoptions.template_operation_ref`), which SQLite 3.35.5 plans as `SCAN`!
    """
    if not idx.get("partial"):
        return False
    idx_sql = (idx.get("sql") or "").strip()
    parsed = _parse_partial_index_ddl(idx_sql)
    if parsed is None:
        return False
    idx_name, parsed_table, parsed_cols, where_pred = parsed

    # 1. Verify leading key prefix matches FK from_cols
    check_cols = idx.get("cols") or parsed_cols
    n_cols = len(from_cols)
    if len(check_cols) < n_cols or [c.lower() for c in check_cols[:n_cols]] != [c.lower() for c in from_cols]:
        return False

    # 2. If live SQLite 3.35.5 schema connection is supplied, run EQP directly against it!
    if conn is not None and child_table and ref_table and to_cols:
        usable, _ = _verify_partial_index_eqp_on_conn(
            conn, child_table, ref_table, from_cols, to_cols, idx.get("name") or idx_name
        )
        return usable

    # 3. Standalone verification: build ephemeral SQLite 3.35.5 :memory: schema respecting column NOT NULL!
    eff_child = child_table or parsed_table
    eff_parent = ref_table or "_fk_parent_probe"
    eff_to_cols = list(to_cols) if to_cols else [f"p_{i}" for i in range(len(from_cols))]

    if col_notnull is None:
        schema_nn = _get_schema_col_notnull_map().get(eff_child.lower(), {})
    else:
        schema_nn = {k.lower(): bool(v) for k, v in col_notnull.items()}

    # Collect all columns referenced in index cols, FK cols, and WHERE predicate
    where_idents = set(re.findall(r'\b([A-Za-z_][A-Za-z0-9_]*)\b', where_pred))
    sql_kw = {"IS", "NOT", "NULL", "AND", "OR", "IN", "LIKE", "GLOB", "BETWEEN", "TRUE", "FALSE"}
    extra_cols = [w for w in sorted(where_idents) if w.upper() not in sql_kw]

    all_child_cols: List[str] = []
    seen_low: Set[str] = set()
    for c in list(from_cols) + list(check_cols) + extra_cols:
        cl = c.lower()
        if cl not in seen_low:
            seen_low.add(cl)
            all_child_cols.append(c)

    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("PRAGMA foreign_keys = ON")
        p_defs = ", ".join(f'"{c}" TEXT NOT NULL' for c in eff_to_cols)
        p_pk = ", ".join(f'"{c}"' for c in eff_to_cols)
        probe.execute(f'CREATE TABLE "{eff_parent}" ({p_defs}, PRIMARY KEY ({p_pk}))')

        c_defs = ['"_probe_id" INTEGER PRIMARY KEY']
        for c in all_child_cols:
            nn_sql = " NOT NULL" if schema_nn.get(c.lower(), False) else ""
            c_defs.append(f'"{c}" TEXT{nn_sql}')
        fk_from = ", ".join(f'"{c}"' for c in from_cols)
        fk_to = ", ".join(f'"{c}"' for c in eff_to_cols)
        c_defs.append(f'FOREIGN KEY ({fk_from}) REFERENCES "{eff_parent}" ({fk_to})')
        probe.execute(f'CREATE TABLE "{eff_child}" ({", ".join(c_defs)})')
        probe.execute(idx_sql)
        usable, _ = _verify_partial_index_eqp_on_conn(
            probe, eff_child, eff_parent, from_cols, eff_to_cols, idx_name
        )
        return usable
    except sqlite3.Error:
        return False
    finally:
        probe.close()


# The real read whose plan the partial-index witness is about (bound by repository symbol, never by line number).
CALIBRATION_ADOPTION_REAL_READ_SYMBOL = "WorkbenchCalibrationAdoptionRepository.latest_adoption"


def _run_partial_fk_index_eqp_self_check(
    tables: Dict[str, Dict[str, Any]],
    all_resolved_sqls: Sequence[Tuple[str, str, str]],
) -> Dict[str, Any]:
    """Empirical SQLite 3.35.5 EQP regression witness on WorkbenchCalibrationAdoptions.template_operation_ref
    (which is NOT NULL): proves `WHERE template_operation_ref IS NOT NULL` produces `SCAN` while a regular
    non-partial index produces `SEARCH` for both lookup (`latest_adoption`) and parent `DELETE`.

    The live DDL declares its own regular index(es) led by this column; they would win the plan and mask the
    partial probe, so the copy drops them first and the partial-vs-regular contrast measures only the probe
    indexes. Before dropping, the real `latest_adoption` read (M1-resolved from the repository source) is planned
    with the declared index(es) intact and must `SEARCH` through one of them.
    """
    child_table, fk_col = "WorkbenchCalibrationAdoptions", "template_operation_ref"
    real_reads = sorted({sql for _loc, sym, sql in all_resolved_sqls if sym == CALIBRATION_ADOPTION_REAL_READ_SYMBOL})
    if len(real_reads) != 1:
        raise RuntimeError(
            f"{CALIBRATION_ADOPTION_REAL_READ_SYMBOL}: expected exactly 1 resolved SQL variant, got {len(real_reads)} "
            "(partial-index witness binding is stale)"
        )
    real_read = real_reads[0]
    partial_sql = (
        "CREATE INDEX idx_probe_cal_partial ON WorkbenchCalibrationAdoptions(template_operation_ref) "
        "WHERE template_operation_ref IS NOT NULL"
    )
    partial_accepted = _is_sqlite_fk_usable_partial_index(
        {"partial": True, "name": "idx_probe_cal_partial", "cols": ["template_operation_ref"], "sql": partial_sql},
        ["template_operation_ref"],
        child_table="WorkbenchCalibrationAdoptions",
        ref_table="WorkbenchEntityRefs",
        to_cols=["ref"],
        col_notnull={"template_operation_ref": True},
    )
    # Also verify a real regular index produces SEARCH on an ephemeral copy of the real schema
    probe = sqlite3.connect(":memory:")
    try:
        configure_connection(probe)
        for source in DDL_SOURCES:
            for _name, ddl in source().items():
                probe.executescript(ddl)
        declared = []
        for _seq, idx_name, _unique, origin, partial in probe.execute(f'PRAGMA index_list("{child_table}")').fetchall():
            lead = probe.execute(f'PRAGMA index_info("{idx_name}")').fetchone()
            if not partial and str(lead[2]) == fk_col:
                if origin != "c":
                    raise RuntimeError(f"{child_table}: competing constraint index `{idx_name}` cannot be dropped for isolation")
                declared.append(str(idx_name))
        alias_to_table, _left, _main = _parse_table_aliases_simple(real_read, set(tables))
        cur, _params, err = _execute_with_auto_bind(probe, "EXPLAIN QUERY PLAN " + real_read, tables, alias_to_table)
        if err is not None:
            raise RuntimeError(f"{CALIBRATION_ADOPTION_REAL_READ_SYMBOL}: EXPLAIN failed on live DDL copy: {err}")
        real_read_eqp = [str(r[-1]) for r in cur.fetchall()]
        real_read_uses_declared = bool(declared) and any(
            re.search(
                rf"\bSEARCH\s+(?:TABLE\s+)?{child_table}\b.*\bUSING\s+(?:COVERING\s+)?INDEX\s+(?:{'|'.join(map(re.escape, declared))})\b",
                ln,
            )
            for ln in real_read_eqp
        )
        for idx_name in declared:
            probe.execute(f'DROP INDEX "{idx_name}"')
        probe.execute(partial_sql)
        _, partial_eqp = _verify_partial_index_eqp_on_conn(
            probe,
            "WorkbenchCalibrationAdoptions",
            "WorkbenchEntityRefs",
            ["template_operation_ref"],
            ["ref"],
            "idx_probe_cal_partial",
        )
        probe.execute("DROP INDEX idx_probe_cal_partial")
        probe.execute(
            "CREATE INDEX idx_probe_cal_regular ON WorkbenchCalibrationAdoptions(template_operation_ref)"
        )
        regular_usable, regular_eqp = _verify_partial_index_eqp_on_conn(
            probe,
            "WorkbenchCalibrationAdoptions",
            "WorkbenchEntityRefs",
            ["template_operation_ref"],
            ["ref"],
            "idx_probe_cal_regular",
        )
    finally:
        probe.close()
    return {
        "target": "WorkbenchCalibrationAdoptions(template_operation_ref) -> WorkbenchEntityRefs(ref)",
        "column_is_notnull": True,
        "partial_where_is_not_null_accepted": partial_accepted,
        "partial_eqp": partial_eqp,
        "regular_index_usable": regular_usable,
        "regular_eqp": regular_eqp,
        "isolated_declared_indexes": declared,
        "declared_index_real_read": {
            "symbol": CALIBRATION_ADOPTION_REAL_READ_SYMBOL,
            "sql": real_read,
            "eqp": real_read_eqp,
            "uses_declared_index": real_read_uses_declared,
        },
    }


def _fk_prefix_index_state(
    tname: str,
    tmeta: Dict[str, Any],
    fk: Dict[str, Any],
    conn: sqlite3.Connection,
) -> Tuple[bool, bool, bool]:
    """`(has_usable_index, via_usable_partial, has_partial_only)` for one FK: a PK prefix, a non-partial index
    prefix, or a partial index that SQLite 3.35.5 EQP on `conn` proves usable all count as usable."""
    from_cols = fk["from_cols"]
    n_cols = len(from_cols)
    if tmeta["pk_cols"][:n_cols] == from_cols:
        return True, False, False
    col_nn = {c: tmeta["columns"][c]["notnull"] for c in from_cols}
    has_partial_only = False
    for idx in tmeta["indexes"]:
        if idx["cols"][:n_cols] != from_cols:
            continue
        if not idx["partial"]:
            return True, False, False
        if _is_sqlite_fk_usable_partial_index(
            idx,
            from_cols,
            conn=conn,
            child_table=tname,
            ref_table=fk["ref_table"],
            to_cols=fk["to_cols"],
            col_notnull=col_nn,
        ):
            return True, True, False
        has_partial_only = True
    return False, False, has_partial_only


def fk_child_index_gaps(tables: Dict[str, Dict[str, Any]], conn: sqlite3.Connection) -> List[Tuple[str, Tuple[str, ...]]]:
    """Every `(child_table, fk_from_cols)` lacking a usable prefix index (same rule as the gate), e.g. for a
    historical `schema.sql` loaded into its own connection."""
    return sorted(
        (tname, tuple(fk["from_cols"]))
        for tname, tmeta in tables.items()
        for fk in tmeta["foreign_keys"]
        if not _fk_prefix_index_state(tname, tmeta, fk, conn)[0]
    )


_FK_ACCESS_PROBE_INDEX = "_v5_fk_access_probe"
# `_verify_fk_access_paths` verdicts; only the first means a new prefix index is needed.
FK_ACCESS_VERDICTS = ("new_index_removes_child_scan", "existing_indexes_serve_access_paths", "no_access_path")


def _verify_fk_access_paths(
    conn: sqlite3.Connection,
    tables: Dict[str, Dict[str, Any]],
    child_table: str,
    from_cols: Sequence[str],
    ref_table: str,
    to_cols: Sequence[str],
    *,
    parent_delete: bool,
    parent_update: bool,
    reader_sqls: Sequence[Tuple[str, str]],  # (loc_key, resolved SQL) of production readers filtering an FK column
) -> Dict[str, Any]:
    """Plan every real access path of one FK child prefix that lacks a usable index, twice on the live schema
    connection: as declared, and with a probe index on exactly the FK prefix.

    Access paths: FK enforcement of the parent `DELETE` / parent-key `UPDATE` when production SQL deletes or updates
    the parent, plus every M1-resolved production SQL variant that filters the child table by an FK column.
    A new index is needed only when the probe turns a `SCAN` of the child table into a `SEARCH` through the probe;
    a by-design full listing that keeps scanning, or a lookup an existing index already serves, does not need one.
    """
    where_parent = " AND ".join(f'"{c}"=?' for c in to_cols)
    statements: List[Tuple[str, str, str]] = []
    if parent_delete:
        statements.append(("parent_delete", ref_table, f'DELETE FROM "{ref_table}" WHERE {where_parent}'))
    if parent_update:
        set_parent = ", ".join(f'"{c}"=?' for c in to_cols)
        statements.append(("parent_key_update", ref_table, f'UPDATE "{ref_table}" SET {set_parent} WHERE {where_parent}'))
    statements.extend(("child_reader", loc, sql) for loc, sql in reader_sqls)

    child_re = re.compile(rf"\b(?:SCAN|SEARCH)\s+(?:TABLE\s+)?{re.escape(child_table)}\b", re.IGNORECASE)
    scan_re = re.compile(rf"\bSCAN\s+(?:TABLE\s+)?{re.escape(child_table)}\b", re.IGNORECASE)
    probe_re = re.compile(rf"\bINDEX\s+{re.escape(_FK_ACCESS_PROBE_INDEX)}\b")
    known_tables = set(tables)

    def _child_plan(sql: str) -> List[str]:
        alias_to_table, _left, _main = _parse_table_aliases_simple(sql, known_tables)
        cur, _params, err = _execute_with_auto_bind(conn, "EXPLAIN QUERY PLAN " + sql, tables, alias_to_table)
        if err is not None:
            raise RuntimeError(f"FK access-path EQP failed for {child_table}({', '.join(from_cols)}): {err} :: {sql[:200]}")
        return [str(r[-1]) for r in cur.fetchall() if child_re.search(str(r[-1]))]

    before = [_child_plan(sql) for _kind, _site, sql in statements]
    cols_sql = ", ".join(f'"{c}"' for c in from_cols)
    conn.execute(f'CREATE INDEX "{_FK_ACCESS_PROBE_INDEX}" ON "{child_table}" ({cols_sql})')
    try:
        after = [_child_plan(sql) for _kind, _site, sql in statements]
    finally:
        conn.execute(f'DROP INDEX "{_FK_ACCESS_PROBE_INDEX}"')

    planned: List[Dict[str, Any]] = []
    for (kind, site, _sql), plan_before, plan_after in zip(statements, before, after):
        if kind != "child_reader" and not plan_before:
            raise RuntimeError(
                f"{kind} of {ref_table} shows no FK lookup of {child_table} in its plan (FK enforcement not planned)"
            )
        scans_before = sum(1 for ln in plan_before if scan_re.search(ln))
        scans_after = sum(1 for ln in plan_after if scan_re.search(ln))
        planned.append({
            "kind": kind,
            "site": site,
            "child_plan": plan_before,
            "child_plan_with_probe_index": plan_after,
            "child_scan": scans_before > 0,
            "scan_removed_by_probe_index": scans_after < scans_before and any(probe_re.search(ln) for ln in plan_after),
        })

    if not planned:
        verdict = "no_access_path"
    elif any(p["scan_removed_by_probe_index"] for p in planned):
        verdict = "new_index_removes_child_scan"
    else:
        verdict = "existing_indexes_serve_access_paths"
    return {
        "verdict": verdict,
        "needs_new_index": verdict == "new_index_removes_child_scan",
        "statements_planned": len(planned),
        "child_scan_statements": sum(1 for p in planned if p["child_scan"]),
        "statements": planned,
    }


def run_fk_missing_child_index_gate(
    tables: Dict[str, Dict[str, Any]],
    all_resolved_sqls: List[Tuple[str, str, str]],  # (loc_key, symbol, sql)
    prod_files: Sequence[str],
    changed: Set[str],
    conn: sqlite3.Connection,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    For every FK from PRAGMA foreign_key_list(child_table), verify whether child_table has a
    usable index (non-partial OR SQLite-usable `WHERE col IS NOT NULL` partial index OR PK)
    whose leading prefix columns match FK from_cols.
    Cross-check parent DELETE/PK-UPDATE and child column query evidence in production SQL
    WITHOUT misattributing another JOINed table's same-named column, then plan those real access paths
    (`_verify_fk_access_paths`) to tell a missing index that would remove a child-table `SCAN` from one that
    existing indexes / the absence of readers make unnecessary.
    """
    # Build evidence index from BOTH resolved SQLs and raw production Python sources
    parent_delete_sites: Dict[str, Set[str]] = defaultdict(set)
    parent_update_col_sites: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    child_col_query_sites: Dict[Tuple[str, str], Set[str]] = defaultdict(set)

    del_re = re.compile(r'\bDELETE\s+FROM\s+"?([A-Za-z_][A-Za-z0-9_]*)"?', re.IGNORECASE)
    upd_re = re.compile(r'\bUPDATE\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\s+SET\s+(.*?)(?:\bWHERE\b|$)', re.IGNORECASE | re.DOTALL)
    known_tables = set(tables.keys())

    def _index_sql_text(loc: str, sql_text: str) -> None:
        for m in del_re.finditer(sql_text):
            tbl = m.group(1)
            if tbl in known_tables:
                parent_delete_sites[tbl].add(loc)
        for m in upd_re.finditer(sql_text):
            tbl = m.group(1)
            if tbl in known_tables:
                set_clause = m.group(2)
                for col in tables[tbl]["ordered_cols"]:
                    if re.search(rf'\b"?{re.escape(col)}"?\s*=', set_clause):
                        parent_update_col_sites[(tbl, col)].add(loc)
        # Check child table column predicates (strictly respecting table alias qualification!)
        alias_map, _, _ = _parse_table_aliases_simple(sql_text, known_tables)
        if not alias_map:
            return
        by_table_aliases: Dict[str, Set[str]] = defaultdict(set)
        for al, tbl in alias_map.items():
            by_table_aliases[tbl].add(al)
        all_query_tables = set(by_table_aliases.keys())
        is_multi_table = len(all_query_tables) > 1
        for tbl, aliases in by_table_aliases.items():
            fk_cols = {c for fk in tables[tbl]["foreign_keys"] for c in fk["from_cols"]}
            for col in fk_cols:
                al_pat = "|".join(re.escape(a) for a in sorted(aliases))
                # 1. Qualified match: `<this_table_alias>.col (=|!=|<>|IN|IS)` (NEVER another table's alias!)
                if re.search(
                    rf'\b(?:{al_pat})\."?{re.escape(col)}"?\s*(?:=|!=|<>|\bIN\s*\(|\bIS\b)',
                    sql_text,
                    re.IGNORECASE,
                ):
                    child_col_query_sites[(tbl, col)].add(loc)
                    continue
                # 2. Unqualified match ONLY if no other table in the query also owns a column with this name,
                #    and strictly NOT preceded by a dot (`other_alias.col` is NEVER matched!)
                other_owns_col = is_multi_table and any(
                    col in tables[ot]["columns"] for ot in all_query_tables if ot != tbl
                )
                if not other_owns_col and re.search(
                    rf'(?<![A-Za-z0-9_.])"?{re.escape(col)}"?\s*(?:=|!=|<>|\bIN\s*\(|\bIS\b)',
                    sql_text,
                    re.IGNORECASE,
                ):
                    child_col_query_sites[(tbl, col)].add(loc)

    for loc, _sym, sql in all_resolved_sqls:
        _index_sql_text(loc, sql)

    # Also scan raw source lines for dynamic DELETE/UPDATE/SELECT SQL that may be dynamic (e.g. `DELETE FROM {table}`)
    # Handle known catalog delete dispatchers like `workbench_resource_state_repo.py`
    for rel in prod_files:
        src = common.read_source(rel)
        for m in del_re.finditer(src):
            tbl = m.group(1)
            if tbl in known_tables:
                ln = src[:m.start()].count("\n") + 1
                parent_delete_sites[tbl].add(f"{rel}:{ln}")
        for m in upd_re.finditer(src):
            tbl = m.group(1)
            if tbl in known_tables:
                ln = src[:m.start()].count("\n") + 1
                set_clause = m.group(2)[:300]
                for col in tables[tbl]["ordered_cols"]:
                    if re.search(rf'\b"?{re.escape(col)}"?\s*=', set_clause):
                        parent_update_col_sites[(tbl, col)].add(f"{rel}:{ln}")

    total_fks = 0
    indexed_fks = 0
    indexed_via_usable_partial = 0
    missing_all: List[Dict[str, Any]] = []
    hits: List[Dict[str, Any]] = []

    for tname, tmeta in sorted(tables.items()):
        for fk in tmeta["foreign_keys"]:
            total_fks += 1
            from_cols = fk["from_cols"]
            ref_table = fk["ref_table"]
            to_cols = fk["to_cols"]

            has_usable_index, usable_partial, has_partial_only = _fk_prefix_index_state(tname, tmeta, fk, conn)
            if has_usable_index:
                indexed_fks += 1
                if usable_partial:
                    indexed_via_usable_partial += 1
                continue

            del_locs = sorted(parent_delete_sites.get(ref_table, set()))
            upd_locs: List[str] = []
            for tc in to_cols:
                upd_locs.extend(sorted(parent_update_col_sites.get((ref_table, tc), set())))
            qry_locs: Set[str] = set()
            for fc in from_cols:
                qry_locs.update(child_col_query_sites.get((tname, fc), set()))
            qry_locs_sorted = sorted(qry_locs)
            access_paths = _verify_fk_access_paths(
                conn,
                tables,
                tname,
                from_cols,
                ref_table,
                to_cols,
                parent_delete=bool(del_locs),
                parent_update=bool(upd_locs),
                reader_sqls=sorted({(loc, sql) for loc, _sym, sql in all_resolved_sqls if loc in qry_locs}),
            )

            rec = {
                "rule": "v5_fk_missing_child_index",
                "severity": "high" if (del_locs or qry_locs_sorted) else "medium",
                "motif": "G",
                "child_table": tname,
                "child_tier": tmeta["tier"],
                "child_cols": from_cols,
                "parent_table": ref_table,
                "parent_cols": to_cols,
                "on_delete": fk["on_delete"],
                "on_update": fk["on_update"],
                "has_partial_index_only": has_partial_only,
                "parent_delete_sites": del_locs[:10],
                "parent_delete_count": len(del_locs),
                "parent_pk_update_sites": upd_locs[:10],
                "child_query_sites": qry_locs_sorted[:10],
                "child_query_count": len(qry_locs_sorted),
                "has_runtime_sql_exposure": bool(del_locs or upd_locs or qry_locs_sorted),
                "access_paths": access_paths,
                "detail": (
                    f"外键 {tname}({', '.join(from_cols)}) -> {ref_table}({', '.join(to_cols)}) 缺少可用前缀索引"
                    f"（父表 DELETE={len(del_locs)} 处, 子列查询={len(qry_locs_sorted)} 处, ON DELETE {fk['on_delete']}）"
                ),
            }
            missing_all.append(rec)
            hits.append(rec)

    stats = {
        "total_foreign_keys": total_fks,
        "indexed_foreign_keys": indexed_fks,
        "indexed_via_usable_partial_not_null": indexed_via_usable_partial,
        "missing_fk_child_indexes": len(missing_all),
        "missing_with_sql_exposure": sum(1 for m in missing_all if m["has_runtime_sql_exposure"]),
        "missing_by_access_verdict": {
            v: sum(1 for m in missing_all if m["access_paths"]["verdict"] == v) for v in FK_ACCESS_VERDICTS
        },
        "partial_index_eqp_self_check": _run_partial_fk_index_eqp_self_check(tables, all_resolved_sqls),
    }
    return stats, hits


# Legit whole-row `SELECT *` negative controls, bound by repository symbol + table (never by line number):
# the M1 run must have evaluated exactly one star site for each, and must not flag it as `confirmed_unused`.
SELECT_STAR_NEGATIVE_CONTROLS: Tuple[Dict[str, str], ...] = (
    {
        "path": "data/repositories/workbench_trial_repo.py",
        "symbol": "WorkbenchTrialRepository.scenario_header",
        "table": "WorkbenchTrialScenarios",
        "consumer": "core/services/workbench/facts/trial_policy.py::load_scenario_with_resources",
        "reason": "require_scenario_header -> load_scenario_with_resources decodes both JSON columns",
    },
    {
        "path": "data/repositories/workbench_resource_table_repo.py",
        "symbol": "WorkbenchResourceTableRepository.page_relations",
        "table": "WorkbenchShiftPatternDays",
        "consumer": "core/models/calendar_periods.py::shift_pattern_fields",
        "reason": "page_relations returns grouped raw rows decoded downstream by shift_pattern_fields",
    },
    {
        "path": "data/repositories/workbench_resource_query_repo.py",
        "symbol": "WorkbenchResourceQueryRepository.create_relations",
        "table": "WorkbenchShiftPatternDays",
        "consumer": "web/routes/workbench/write_context.py::WriteContextFactory.for_snapshot (read_context.fact_value)",
        "reason": "create_relations returns whole shift_pattern rows signed/verified by the write-context ticket facts",
    },
)


def _select_star_negative_controls(
    tables: Dict[str, Dict[str, Any]],
    all_consumed: List[Dict[str, Any]],
    unknown_indirect: List[Dict[str, Any]],
    star_hits: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    evaluated: Dict[Tuple[str, str, str], List[Tuple[str, str]]] = defaultdict(list)
    for rec in all_consumed:
        path, line = rec["location"].rsplit(":", 1)
        evaluated[(path, rec["symbol"], rec["table"])].append((line, "all_consumed"))
    for rec in unknown_indirect:
        evaluated[(rec["path"], rec["symbol"], rec["table"])].append((str(rec["line"]), "unknown_indirect_consumption"))
    for h in star_hits:
        if h["rule"] == "v5_select_star_unused_json_cols":
            evaluated[(h["path"], h["symbol"], h["table"])].append((str(h["line"]), "confirmed_unused"))
    out: List[Dict[str, Any]] = []
    for spec in SELECT_STAR_NEGATIVE_CONTROLS:
        found = evaluated[(spec["path"], spec["symbol"], spec["table"])]
        if len(found) != 1:
            raise RuntimeError(
                f"SELECT * negative control {spec['symbol']} ({spec['table']}) expects exactly 1 evaluated star site, "
                f"got {found} (probe binding is stale)"
            )
        line, status = found[0]
        out.append({
            "consumer": spec["consumer"],
            "source_site": f"{spec['path']}:{line}",
            "symbol": spec["symbol"],
            "cols": tables[spec["table"]]["json_cols"],
            "reason": spec["reason"],
            "consumption_status": status,
            "excluded_from_confirmed_unused": status != "confirmed_unused",
        })
    return out


# ==============================================================================
# 11. Main Driver
# ==============================================================================

def main() -> None:
    assert sqlite3.sqlite_version == "3.35.5", f"Expected SQLite 3.35.5, got {sqlite3.sqlite_version}"
    changed = load_v5_changed_set()
    prod_files = common.prod_py_files()
    js_files = common.frontend_js_files()

    # Pre-parse all production Python files once with parent links
    parsed_py_cache: Dict[str, Tuple[ast.Module, List[str]]] = {}
    for rel in prod_files:
        parsed = common.parse_with_parents(rel)
        parsed_py_cache[rel] = parsed
        _PARSED_MODULE_AST_CACHE[rel] = parsed

    conn, tables, schema_enums, triggers, seed_errors = build_in_memory_schema(prod_files)
    known_tables = set(tables.keys())

    tier_counts = Counter(t["tier"] for t in tables.values())
    print(
        f"[v5_schema_and_sql_oracle] SQLite {sqlite3.sqlite_version} booted :memory: with {len(tables)} tables "
        f"(fact={tier_counts['fact']}, master_template={tier_counts['master_template']}, "
        f"dim_config={tier_counts['dim_config']}, triggers={len(triggers)}, "
        f"schema_enums={len(schema_enums)}, seed_errors={len(seed_errors)})"
    )

    # Gate 2: Trigger EQP Regression Gate
    trigger_stats, trigger_hits = run_trigger_eqp_gate(conn, triggers, tables)
    print(
        f"[v5_schema_and_sql_oracle] Trigger EQP: triggers={trigger_stats['triggers_analyzed']}, "
        f"body_stmts={trigger_stats['body_statements_total']} (eqp_run={trigger_stats['body_statements_eqp_run']}, "
        f"pure_raise={trigger_stats['body_statements_pure_raise_skipped']}), when_subq={trigger_stats['when_subqueries_analyzed']}, "
        f"ok={trigger_stats['statements_eqp_ok']}, errors={trigger_stats['statements_eqp_error_count']}, "
        f"scan_findings={trigger_stats['trigger_scan_findings']}"
    )

    # Gate 3: Schema CHECK Enum vs Code Literal Sets
    enum_stats, enum_hits = run_schema_check_enum_gate(schema_enums, prod_files, js_files, changed, parsed_py_cache)
    print(
        f"[v5_schema_and_sql_oracle] CHECK Enum Gate: enums={enum_stats['schema_enums_count']}, "
        f"code_sets={enum_stats['code_literal_sets_scanned']}, mismatches={enum_stats['mismatch_hits']}"
    )

    # Build cross-file caller index once for SELECT * unused JSON column checking
    caller_index = _build_method_caller_index(prod_files, parsed_py_cache)

    bucket_counts = Counter()
    all_site_records: List[Dict[str, Any]] = []
    all_resolved_sqls: List[Tuple[str, str, str]] = []
    eqp_and_star_hits: List[Dict[str, Any]] = []
    sql_site_shapes: Dict[str, Dict[str, Any]] = {}
    repo_method_shapes: Dict[str, Dict[str, Any]] = {}
    method_site_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    # Informational / diagnostic stats (retired noise tracked only in stats!)
    subquery_auto_index_sites: Set[str] = set()
    partial_variant_error_sites = 0
    select_star_all_json_consumed_excluded: List[Dict[str, Any]] = []
    select_star_unknown_indirect_excluded: List[Dict[str, Any]] = []
    temp_btree_excluded_overflow_guard: List[str] = []
    temp_btree_excluded_inner_limit: List[str] = []

    for rel in prod_files:
        file_bucket = common.bucket_of(rel, changed)
        tree, lines = parsed_py_cache[rel]
        sites = _collect_sql_sites_in_file(rel, tree, lines)

        for site in sites:
            raw_variants: List[Tuple[str, str]] = site["raw_variants"]
            loc_key = f"{rel}:{site['line']}"
            qual_key = f"{rel}::{site['symbol']}"
            mname = site["method"]
            eff_fetch_kind = _effective_fetch_kind(site["call_node"], mname)
            return_kind = _classify_method_return_kind_strict(site["fn_node"], site["call_node"], mname)

            ddl_kinds = [_is_ddl_or_tx(s) for s, _ in raw_variants]
            is_tx_begin = (
                rel == "core/infrastructure/transaction.py"
                and "begin_sql" in site["snippet"]
            )
            if (
                mname == "executescript"
                or is_tx_begin
                or (ddl_kinds and all(k is not None for k in ddl_kinds))
            ):
                bucket_counts["ddl_excluded"] += 1
                all_site_records.append({
                    "location": loc_key,
                    "path": rel,
                    "line": site["line"],
                    "symbol": site["symbol"],
                    "method": mname,
                    "fetch_kind": eff_fetch_kind,
                    "file_bucket": file_bucket,
                    "sql_bucket": "ddl_excluded",
                    "ddl_kind": (
                        "ddl_script" if mname == "executescript"
                        else ("tx_or_admin" if is_tx_begin else ddl_kinds[0])
                    ),
                    "snippet": site["snippet"],
                })
                continue

            # Evaluate EVERY concrete variant independently (NEVER let success hide failure!)
            eqp_variant_results: List[Dict[str, Any]] = []
            shape_variant_results: List[Dict[str, Any]] = []
            variant_errors: List[Dict[str, Any]] = []
            dynamic_variant_count = 0

            for raw_sql, path_cond in raw_variants:
                if _is_ddl_or_tx(raw_sql) is not None:
                    continue
                norm_sql, norm_flags = _normalize_safe_non_predicate_slots(raw_sql)
                if "__DYN__" in norm_sql or not norm_sql.strip():
                    dynamic_variant_count += 1
                    continue

                alias_to_table, _left_aliases, main_tables = _parse_table_aliases_simple(norm_sql, known_tables)
                cur, params, err = _execute_with_auto_bind(conn, "EXPLAIN QUERY PLAN " + norm_sql, tables, alias_to_table)
                if err is not None or cur is None:
                    err_low = (err or "").lower()
                    kind = (
                        "udf_or_schema_missing"
                        if any(tok in err_low for tok in ("no such function", "no such table", "no such column", "no such module"))
                        else "sqlite_rejected"
                    )
                    variant_errors.append({
                        "path_cond": path_cond,
                        "kind": kind,
                        "error": err or "",
                        "sql": " ".join(norm_sql.split())[:220],
                    })
                    continue

                eqp_rows = [tuple(r) for r in cur.fetchall()]
                plan_lines = [str(r[-1]) for r in eqp_rows]
                eqp_parsed = _parse_eqp_tree(eqp_rows, alias_to_table, known_tables, tables)

                all_resolved_sqls.append((loc_key, site["symbol"], norm_sql))
                eqp_variant_results.append({
                    "path_cond": path_cond,
                    "sql": norm_sql,
                    "norm_flags": norm_flags,
                    "eqp_lines": plan_lines,
                    "eqp_parsed": eqp_parsed,
                    "alias_to_table": alias_to_table,
                    "main_tables": sorted(main_tables),
                })

                shape = _analyze_select_shape_and_nullability(conn, norm_sql, tables, alias_to_table)
                if shape is not None:
                    shape["path_cond"] = path_cond
                    shape["tables"] = sorted(set(alias_to_table.values()))
                    shape_variant_results.append(shape)

            # Classify site bucket while preserving BOTH succeeded and failed variants!
            if eqp_variant_results:
                site_sql_bucket = "eqp_analyzed"
                if variant_errors:
                    partial_variant_error_sites += 1
            elif variant_errors:
                udf_errs = [e for e in variant_errors if e["kind"] == "udf_or_schema_missing"]
                site_sql_bucket = "udf_or_schema_missing" if udf_errs else "sqlite_rejected"
            else:
                site_sql_bucket = "true_dynamic"

            bucket_counts[site_sql_bucket] += 1
            site_rec: Dict[str, Any] = {
                "location": loc_key,
                "path": rel,
                "line": site["line"],
                "symbol": site["symbol"],
                "method": mname,
                "fetch_kind": eff_fetch_kind,
                "return_kind": return_kind,
                "file_bucket": file_bucket,
                "sql_bucket": site_sql_bucket,
                "variant_count": len(eqp_variant_results),
                "variant_error_count": len(variant_errors),
                "dynamic_variant_count": dynamic_variant_count,
                "snippet": site["snippet"],
            }
            if variant_errors:
                site_rec["variant_errors"] = variant_errors
                site_rec["error"] = variant_errors[0]["error"]
            if site_sql_bucket == "true_dynamic":
                site_rec["raw_sql_sample"] = " ".join(raw_variants[0][0].split())[:200]
            if eqp_variant_results:
                site_rec["variants"] = [
                    {
                        "path_cond": v["path_cond"],
                        "sql": " ".join(v["sql"].split())[:260],
                        "norm_flags": v["norm_flags"],
                        "eqp": v["eqp_lines"],
                    }
                    for v in eqp_variant_results
                ]
            all_site_records.append(site_rec)

            # Emit precision-hardened V5 EQP & SELECT * rules (deduped per site & rule target)
            emitted_rules_for_site: Set[Tuple[str, str]] = set()
            is_overflow_guard = _is_limit_plus_one_overflow_guard(site["call_node"], site["fn_node"])

            for vr in eqp_variant_results:
                nsql = vr["sql"]
                ep = vr["eqp_parsed"]
                plan_lines = vr["eqp_lines"]
                plan_text = " | ".join(plan_lines)
                has_where_or_join = bool(re.search(r"\b(?:WHERE|JOIN)\b", nsql, re.IGNORECASE))
                has_outer_limit = _has_outermost_limit(nsql)
                has_any_limit = bool(re.search(r"\bLIMIT\b", nsql, re.IGNORECASE))

                if ep["subquery_auto_indexes"]:
                    subquery_auto_index_sites.add(loc_key)

                # Rule A: v5_eqp_base_table_scan (ONLY base-table SCAN without USING on fact or master_template with WHERE/JOIN)
                if has_where_or_join and ep["base_table_scans"]:
                    for item in ep["base_table_scans"]:
                        tbl = item["table"]
                        tier = item["table_tier"]
                        rk = ("v5_eqp_base_table_scan", tbl)
                        if rk not in emitted_rules_for_site:
                            emitted_rules_for_site.add(rk)
                            eqp_and_star_hits.append({
                                "rule": "v5_eqp_base_table_scan",
                                "severity": "high" if tier == "fact" else "medium",
                                "motif": "G",
                                "path": rel,
                                "line": site["line"],
                                "symbol": site["symbol"],
                                "bucket": file_bucket,
                                "table": tbl,
                                "table_tier": tier,
                                "path_cond": vr["path_cond"],
                                "eqp": plan_lines,
                                "detail": f"EQP 实证 {tier} 表 {tbl} 在带 WHERE/JOIN 查询中触发无索引基表 SCAN TABLE",
                                "snippet": f"{' '.join(nsql.split())[:100]}  ==>  {item['plan_line']}",
                            })

                # Rule B: v5_eqp_list_subquery_full_index_scan (LIST SUBQUERY -> SCAN TABLE ... USING [COVERING] INDEX)
                if ep["list_subquery_index_scans"]:
                    for item in ep["list_subquery_index_scans"]:
                        tbl = item["table"]
                        rk = ("v5_eqp_list_subquery_full_index_scan", tbl)
                        if rk not in emitted_rules_for_site:
                            emitted_rules_for_site.add(rk)
                            eqp_and_star_hits.append({
                                "rule": "v5_eqp_list_subquery_full_index_scan",
                                "severity": "high",
                                "motif": "G",
                                "path": rel,
                                "line": site["line"],
                                "symbol": site["symbol"],
                                "bucket": file_bucket,
                                "table": tbl,
                                "table_tier": item["table_tier"],
                                "list_subquery": item["list_subquery"],
                                "path_cond": vr["path_cond"],
                                "eqp": plan_lines,
                                "detail": f"EQP 实证 {item['list_subquery']} 内对 {item['table_tier']} 表 {tbl} 触发全索引扫描（{item['plan_line']}）",
                                "snippet": f"{' '.join(nsql.split())[:100]}  ==>  {item['plan_line']}",
                            })

                # Rule C: v5_eqp_base_table_auto_index (ONLY base table, NEVER subquery!)
                if ep["base_table_auto_indexes"]:
                    rk = ("v5_eqp_base_table_auto_index", "site")
                    if rk not in emitted_rules_for_site:
                        emitted_rules_for_site.add(rk)
                        eqp_and_star_hits.append({
                            "rule": "v5_eqp_base_table_auto_index",
                            "severity": "high",
                            "motif": "G",
                            "path": rel,
                            "line": site["line"],
                            "symbol": site["symbol"],
                            "bucket": file_bucket,
                            "path_cond": vr["path_cond"],
                            "automatic_indexes": ep["base_table_auto_indexes"],
                            "eqp": plan_lines,
                            "detail": f"EQP 硬证据：基表临时构建 {'; '.join(ep['base_table_auto_indexes'])}",
                            "snippet": plan_text[:180],
                        })

                # Rule D: v5_eqp_temp_btree_outer_limit (outermost LIMIT + outer TEMP B-TREE + NOT limit+1 overflow guard)
                if ep["outer_temp_btree_order_by"]:
                    if has_outer_limit:
                        if is_overflow_guard:
                            if loc_key not in temp_btree_excluded_overflow_guard:
                                temp_btree_excluded_overflow_guard.append(loc_key)
                        else:
                            rk = ("v5_eqp_temp_btree_outer_limit", "outer_limit")
                            if rk not in emitted_rules_for_site:
                                emitted_rules_for_site.add(rk)
                                eqp_and_star_hits.append({
                                    "rule": "v5_eqp_temp_btree_outer_limit",
                                    "severity": "medium",
                                    "motif": "E",
                                    "path": rel,
                                    "line": site["line"],
                                    "symbol": site["symbol"],
                                    "bucket": file_bucket,
                                    "path_cond": vr["path_cond"],
                                    "eqp": plan_lines,
                                    "detail": "EQP 实证外层带 LIMIT 查询触发 USE TEMP B-TREE FOR ORDER BY（非 limit+1 溢出守卫，无法走索引有序早停）",
                                    "snippet": f"{' '.join(nsql.split())[:110]}  ==>  {plan_text[:110]}",
                                })
                    elif has_any_limit:
                        if loc_key not in temp_btree_excluded_inner_limit:
                            temp_btree_excluded_inner_limit.append(loc_key)

                # Rule E: v5_select_star_unused_json_cols (ONLY when provably unused — NOT consumed & NOT unknown indirect/whole-row consumption!)
                star_targets = _select_star_targets(nsql, vr["alias_to_table"], set(vr["main_tables"]))
                for star_expr, tbl in star_targets:
                    tmeta = tables[tbl]
                    if tmeta["json_cols"]:
                        rk = ("v5_select_star_unused_json_cols", tbl)
                        if rk not in emitted_rules_for_site:
                            emitted_rules_for_site.add(rk)
                            consumed_j, unused_j, ev_srcs, consumption_status = _check_json_cols_consumed(
                                tmeta["json_cols"],
                                site["fn_node"],
                                site["cls_node"],
                                return_kind,
                                rel,
                                site["symbol"],
                                parsed_py_cache,
                                caller_index,
                            )
                            if consumption_status == "all_consumed":
                                select_star_all_json_consumed_excluded.append({
                                    "location": loc_key,
                                    "symbol": site["symbol"],
                                    "table": tbl,
                                    "json_cols": tmeta["json_cols"],
                                    "consumption_status": "all_consumed",
                                    "json_cols_consumed": True,
                                    "evidence": ev_srcs[:6],
                                })
                            elif consumption_status == "unknown_indirect_consumption":
                                select_star_unknown_indirect_excluded.append({
                                    "location": loc_key,
                                    "path": rel,
                                    "line": site["line"],
                                    "symbol": site["symbol"],
                                    "table": tbl,
                                    "json_cols": tmeta["json_cols"],
                                    "consumed_json_cols": consumed_j,
                                    "unproven_json_cols": unused_j,
                                    "consumption_status": "unknown_indirect_consumption",
                                    "evidence": ev_srcs[:8],
                                })
                            else:
                                eqp_and_star_hits.append({
                                    "rule": "v5_select_star_unused_json_cols",
                                    "severity": "medium",
                                    "motif": "E",
                                    "path": rel,
                                    "line": site["line"],
                                    "symbol": site["symbol"],
                                    "bucket": file_bucket,
                                    "table": tbl,
                                    "table_tier": tmeta["tier"],
                                    "col_count": tmeta["col_count"],
                                    "json_cols": tmeta["json_cols"],
                                    "consumed_json_cols": consumed_j,
                                    "unused_json_cols": unused_j,
                                    "consumption_status": "confirmed_unused",
                                    "json_cols_consumed": False,
                                    "evidence": ev_srcs[:6],
                                    "detail": (
                                        f"SELECT {star_expr} 读取 {tbl}({tmeta['col_count']} 列) 的大 JSON 列，其中 "
                                        f"{unused_j} 未被本方法及闭合调用方消费（已消费 {consumed_j}）"
                                    ),
                                    "snippet": " ".join(nsql.split())[:150],
                                })

            # Aggregate callsite-level SQL result shape across variants
            if shape_variant_results:
                base_keys = shape_variant_results[0]["must_keys"]
                inter_keys_set = set(base_keys)
                union_keys_order: List[str] = list(base_keys)
                inter_nn_set = set(shape_variant_results[0]["nonnull_keys"])
                all_tables_set: Set[str] = set(shape_variant_results[0]["tables"])
                all_ungrouped_agg = shape_variant_results[0]["is_ungrouped_agg"]

                for sv in shape_variant_results[1:]:
                    inter_keys_set &= set(sv["must_keys"])
                    for k in sv["must_keys"]:
                        if k not in union_keys_order:
                            union_keys_order.append(k)
                    inter_nn_set &= set(sv["nonnull_keys"])
                    all_tables_set |= set(sv["tables"])
                    all_ungrouped_agg = all_ungrouped_agg and sv["is_ungrouped_agg"]

                must_keys = [k for k in base_keys if k in inter_keys_set]
                nonnull_keys = [k for k in must_keys if k in inter_nn_set]
                nullable_keys = [k for k in must_keys if k not in inter_nn_set]
                row_may_be_missing = (
                    eff_fetch_kind in ("fetchone", "fetchvalue")
                    and not all_ungrouped_agg
                )

                site_shape = {
                    "location": loc_key,
                    "path": rel,
                    "line": site["line"],
                    "symbol": site["symbol"],
                    "qualified_symbol": qual_key,
                    "method": mname,
                    "fetch_kind": eff_fetch_kind,
                    "return_kind": return_kind,
                    "tables": sorted(all_tables_set),
                    "must_keys": must_keys,
                    "may_keys": union_keys_order,
                    "nonnull_keys": nonnull_keys,
                    "nullable_keys": nullable_keys,
                    "row_may_be_missing": row_may_be_missing,
                    "is_ungrouped_agg": all_ungrouped_agg,
                    "column_lineage": shape_variant_results[0]["column_lineage"],
                }
                sql_site_shapes[loc_key] = site_shape
                method_site_groups[qual_key].append(site_shape)

    # Gate 1: FK Missing Child Index Gate (uses live SQLite 3.35.5 conn for partial-index EQP verification!)
    fk_stats, fk_hits = run_fk_missing_child_index_gate(tables, all_resolved_sqls, prod_files, changed, conn)
    print(
        f"[v5_schema_and_sql_oracle] FK Index Gate: total_fks={fk_stats['total_foreign_keys']}, "
        f"indexed={fk_stats['indexed_foreign_keys']}, missing={fk_stats['missing_fk_child_indexes']} "
        f"(with_sql_exposure={fk_stats['missing_with_sql_exposure']}, by_access_verdict={fk_stats['missing_by_access_verdict']})"
    )
    partial_check = fk_stats["partial_index_eqp_self_check"]
    print(
        f"[v5_schema_and_sql_oracle] Partial-index witness ({partial_check['target']}): "
        f"isolated_declared={partial_check['isolated_declared_indexes']}, "
        f"partial_accepted={partial_check['partial_where_is_not_null_accepted']}, "
        f"partial_lookup_scan={partial_check['partial_eqp']['lookup_has_scan']}, "
        f"regular_usable={partial_check['regular_index_usable']}, "
        f"real_read_uses_declared={partial_check['declared_index_real_read']['uses_declared_index']}"
    )

    # Assemble repo_method_shapes ONLY for methods whose return expression is provably direct unaltered!
    skipped_transformed_methods = 0
    for qual_key, site_list in sorted(method_site_groups.items()):
        direct_sites = [s for s in site_list if s["return_kind"] in ("direct_row", "direct_rows", "direct_value")]
        if not direct_sites:
            skipped_transformed_methods += 1
            continue
        p0 = direct_sites[0]
        inter_must = set(p0["must_keys"])
        union_may = list(p0["may_keys"])
        inter_nn = set(p0["nonnull_keys"])
        all_tbls = set(p0["tables"])
        for s in direct_sites[1:]:
            inter_must &= set(s["must_keys"])
            for k in s["may_keys"]:
                if k not in union_may:
                    union_may.append(k)
            inter_nn &= set(s["nonnull_keys"])
            all_tbls |= set(s["tables"])

        must_keys = [k for k in p0["must_keys"] if k in inter_must]
        nonnull_keys = [k for k in must_keys if k in inter_nn]
        nullable_keys = [k for k in must_keys if k not in inter_nn]
        repo_method_shapes[qual_key] = {
            "qualified_symbol": qual_key,
            "path": p0["path"],
            "symbol": p0["symbol"],
            "return_kind": p0["return_kind"] if len(direct_sites) == 1 else "direct_multi",
            "fetch_kind": p0["fetch_kind"],
            "tables": sorted(all_tbls),
            "must_keys": must_keys,
            "may_keys": union_may,
            "nonnull_keys": nonnull_keys,
            "nullable_keys": nullable_keys,
            "row_may_be_missing": any(s["row_may_be_missing"] for s in direct_sites),
            "sites": [
                {
                    "location": s["location"],
                    "line": s["line"],
                    "fetch_kind": s["fetch_kind"],
                    "return_kind": s["return_kind"],
                    "must_keys": s["must_keys"],
                    "nonnull_keys": s["nonnull_keys"],
                    "row_may_be_missing": s["row_may_be_missing"],
                    "column_lineage": s["column_lineage"],
                }
                for s in direct_sites
            ],
        }

    # Combine active V5 hits (retired generic schema_check_enum_mismatch kept in retired_informational_hits!)
    all_hits = fk_hits + trigger_hits + eqp_and_star_hits

    by_rule: Dict[str, Dict[str, int]] = {}
    for h in all_hits:
        r = h["rule"]
        if r not in by_rule:
            by_rule[r] = {"total": 0, "A": 0, "B": 0, "schema": 0}
        by_rule[r]["total"] += 1
        b = h.get("bucket")
        if b in ("A", "B"):
            by_rule[r][b] += 1
        else:
            by_rule[r]["schema"] += 1

    output = {
        "sqlite_version": sqlite3.sqlite_version,
        "table_count": len(tables),
        "table_tier_counts": {
            "fact": tier_counts["fact"],
            "master_template": tier_counts["master_template"],
            "dim_config": tier_counts["dim_config"],
        },
        "seed_errors": seed_errors,
        "schema_gates": {
            "fk_missing_child_index": fk_stats,
            "trigger_eqp_regression": trigger_stats,
            "schema_check_enum_mismatch": enum_stats,
        },
        "stats": {
            "subquery_auto_index_sites_informational": sorted(subquery_auto_index_sites),
            "subquery_auto_index_site_count": len(subquery_auto_index_sites),
            "partial_variant_error_sites": partial_variant_error_sites,
            "select_star_all_json_consumed_excluded_count": len(select_star_all_json_consumed_excluded),
            "select_star_all_json_consumed_excluded": select_star_all_json_consumed_excluded,
            "select_star_unknown_indirect_excluded_count": len(select_star_unknown_indirect_excluded),
            "select_star_unknown_indirect_excluded": select_star_unknown_indirect_excluded,
            "select_star_negative_controls": _select_star_negative_controls(
                tables,
                select_star_all_json_consumed_excluded,
                select_star_unknown_indirect_excluded,
                eqp_and_star_hits,
            ),
            "temp_btree_excluded_overflow_guard": temp_btree_excluded_overflow_guard,
            "temp_btree_excluded_inner_limit": temp_btree_excluded_inner_limit,
            "sql_site_shapes_count": len(sql_site_shapes),
            "repo_method_shapes_direct_only_count": len(repo_method_shapes),
            "repo_methods_transformed_excluded_count": skipped_transformed_methods,
        },
        "bucket_counts": {
            "eqp_analyzed": bucket_counts["eqp_analyzed"],
            "true_dynamic": bucket_counts["true_dynamic"],
            "udf_or_schema_missing": bucket_counts["udf_or_schema_missing"],
            "sqlite_rejected": bucket_counts["sqlite_rejected"],
            "ddl_excluded": bucket_counts["ddl_excluded"],
            "total_sites": sum(bucket_counts.values()),
        },
        "tables": tables,
        "schema_enums": schema_enums,
        "triggers_count": len(triggers),
        "sql_site_shapes": sql_site_shapes,
        "repo_method_shapes": repo_method_shapes,
        "by_rule": by_rule,
        "hits": all_hits,
        "retired_informational_hits": enum_hits,
        "sites": all_site_records,
    }
    out_path = common.save_json("v5_sql_schema.json", output)

    print(f"[v5_schema_and_sql_oracle] saved -> {out_path}")
    print(f"[v5_schema_and_sql_oracle] buckets={output['bucket_counts']}")
    print(
        f"[v5_schema_and_sql_oracle] sql_site_shapes={len(sql_site_shapes)}, "
        f"repo_method_shapes(direct_only)={len(repo_method_shapes)} "
        f"(excluded transformed={skipped_transformed_methods}), total_hits={len(all_hits)}"
    )
    for r, st in sorted(by_rule.items(), key=lambda kv: -kv[1]["total"]):
        print(f"  {r:38s} total={st['total']:4d}  A={st['A']:3d}  B={st['B']:3d}  schema={st['schema']:3d}")


if __name__ == "__main__":
    main()
