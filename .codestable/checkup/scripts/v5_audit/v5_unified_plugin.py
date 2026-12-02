"""V5 Module 4: Unified Single-Run Dynamic Ledger + Physical Tx/Request Scoping
+ Empirical Mock-vs-Real Classification + AST __code__ Targeted Value Probe.

Loaded via `-p v5_unified_plugin` inside the same process as `coverage.py --branch`.
Writes ONLY under `/tmp/aps_full_ast_audit/`. Zero modifications to the repository.
"""
from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import types
import unittest.mock
import weakref
from collections import Counter, defaultdict
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

import pytest

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

REPO_ROOT = common.REPO_ROOT
OUT_PATH = (
    os.environ.get("V5_UNIFIED_DYNAMIC_OUT")
    or os.path.join(common.OUT_DIR, f"v5_unified_dynamic.direct.{os.getpid()}.json")
)

_PRODUCT_PREFIXES = (
    REPO_ROOT + "/core/",
    REPO_ROOT + "/data/",
    REPO_ROOT + "/web/",
)
_TEST_PREFIX = REPO_ROOT + "/tests/"
_BASE_REPO_SUFFIX = "/data/repositories/base_repo.py"
_THIS_FILE = os.path.abspath(__file__)

# Regexes (used AFTER fast SQL classification!)
_RE_LINE_COMMENT = re.compile(r"--[^\n]*")
_RE_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_RE_STR_LIT = re.compile(r"'(?:''|[^'])*'")
_RE_NUM_LIT = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])")
_RE_NAMED_PARAM = re.compile(r":[A-Za-z_][A-Za-z0-9_]*")
_RE_IN_LIST = re.compile(r"\bIN\s*\(\s*\?(?:\s*,\s*\?)*\s*\)", re.IGNORECASE)
_RE_VALUES_LIST = re.compile(
    r"\bVALUES\s*(?:\(\s*\?(?:\s*,\s*\?)*\s*\)\s*,?\s*)+", re.IGNORECASE
)
_RE_WS = re.compile(r"\s+")

_RE_INSERT_TBL = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+[A-Z]+)?|REPLACE)\s+INTO\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_RE_UPDATE_TBL = re.compile(
    r"\bUPDATE(?:\s+OR\s+[A-Z]+)?\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_RE_DELETE_TBL = re.compile(
    r"\bDELETE\s+FROM\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_RE_READ_TBL = re.compile(
    r"\b(?:FROM|JOIN)\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_RE_SAVEPOINT_NAME = re.compile(
    r"^\s*(?:SAVEPOINT|RELEASE(?:\s+SAVEPOINT)?|ROLLBACK(?:\s+TRANSACTION)?\s+TO(?:\s+SAVEPOINT)?)\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?",
    re.IGNORECASE,
)
_RE_WHERE_LIT = re.compile(
    r"\bWHERE\b.*?(?=\b(?:ORDER\s+BY|GROUP\s+BY|LIMIT|UNION|EXCEPT|INTERSECT)\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_RE_EQ_LIT = re.compile(
    r"=\s*(?:'([^']{2,80})'|(\d{1,12}))", re.IGNORECASE
)

_SQL_KW_SKIP = frozenset(
    {
        "SELECT", "WHERE", "SET", "VALUES", "ON", "USING", "AS",
        "INNER", "LEFT", "RIGHT", "OUTER", "CROSS", "NATURAL",
        "GROUP", "ORDER", "LIMIT", "OFFSET", "UNION", "EXCEPT",
        "INTERSECT", "JSON_EACH", "JSON_TREE", "SQLITE_MASTER",
        "SQLITE_TEMP_MASTER", "SQLITE_SCHEMA",
    }
)

_RE_TRIG_EVENT = re.compile(
    r"\b(?:BEFORE|AFTER|INSTEAD\s+OF)\s+(INSERT|UPDATE|DELETE)\b",
    re.IGNORECASE,
)
_DERIVED_IDENTITY_KEY_COL: Dict[str, str] = common.DERIVED_IDENTITY_KEY_COL

# Lazy-loaded schema metadata: table PK/UNIQUE key sets & trigger write targets (+ identity kind)
_SCHEMA_META_LOCK = threading.Lock()
_SCHEMA_META_LOADED = False
_SCHEMA_KEY_SETS: Dict[str, List[FrozenSet[str]]] = {}
_SCHEMA_SINGLE_INT_PK: Dict[str, str] = {}
_SCHEMA_TRIGGER_TARGET_KINDS: Dict[Tuple[str, str], List[Tuple[str, Optional[str]]]] = {}


def _ensure_schema_metadata() -> None:
    global _SCHEMA_META_LOADED
    if _SCHEMA_META_LOADED:
        return
    with _SCHEMA_META_LOCK:
        if _SCHEMA_META_LOADED:
            return
        conn = _boot_eqp_memory_db()
        try:
            all_tables: Set[str] = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            key_sets: Dict[str, List[FrozenSet[str]]] = {}
            int_pks: Dict[str, str] = {}
            derived_has_kind: Set[str] = set()
            for tbl in all_tables:
                tcols = conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                if tbl in _DERIVED_IDENTITY_KEY_COL and any(str(r[1]).lower() == "kind" for r in tcols):
                    derived_has_kind.add(tbl)
                pk_entries = sorted(
                    [(int(r[5]), str(r[1]).lower(), str(r[2] or "").upper()) for r in tcols if int(r[5] or 0) > 0],
                    key=lambda x: x[0],
                )
                sets_for_tbl: List[FrozenSet[str]] = []
                if pk_entries:
                    pk_fset = frozenset(c for _, c, _ in pk_entries)
                    sets_for_tbl.append(pk_fset)
                    if len(pk_entries) == 1 and "INT" in pk_entries[0][2]:
                        int_pks[tbl] = pk_entries[0][1]
                for idx_row in conn.execute(f'PRAGMA index_list("{tbl}")').fetchall():
                    # (seq, name, unique, origin, partial) — exclude partial unique indexes (partial == 1)
                    if int(idx_row[2] or 0) == 1 and int(idx_row[4] or 0) == 0:
                        idx_name = str(idx_row[1])
                        icols = [
                            str(ir[2]).lower()
                            for ir in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                            if ir[2]
                        ]
                        if icols:
                            u_fset = frozenset(icols)
                            if u_fset not in sets_for_tbl:
                                sets_for_tbl.append(u_fset)
                key_sets[tbl] = sets_for_tbl

            # Build (source_table, write_op) -> set of (target_table, entity_kind) pairs
            trig_target_kinds: Dict[Tuple[str, str], Set[Tuple[str, Optional[str]]]] = defaultdict(set)
            for tbl_name, trig_sql in conn.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL"
            ).fetchall():
                if not tbl_name or not trig_sql:
                    continue
                ev_m = _RE_TRIG_EVENT.search(trig_sql)
                ev_op = ev_m.group(1).upper() if ev_m else ""
                if not ev_op:
                    continue
                seen_tgts_in_trig: Set[str] = set()
                for rx in (_RE_INSERT_TBL, _RE_UPDATE_TBL, _RE_DELETE_TBL):
                    for m in rx.finditer(trig_sql):
                        tgt = m.group(1)
                        if tgt in all_tables and tgt != tbl_name:
                            seen_tgts_in_trig.add(tgt)
                for tgt in seen_tgts_in_trig:
                    if tgt in derived_has_kind:
                        kinds = common.extract_trigger_entity_kinds(trig_sql, tgt)
                        if not kinds:
                            raise RuntimeError(
                                f"Derived identity trigger on {tbl_name} ({ev_op}) -> {tgt} has no literal kind constant"
                            )
                        for kind_val in kinds:
                            trig_target_kinds[(tbl_name, ev_op)].add((tgt, kind_val))
                    else:
                        trig_target_kinds[(tbl_name, ev_op)].add((tgt, None))
            _SCHEMA_KEY_SETS.update(key_sets)
            _SCHEMA_SINGLE_INT_PK.update(int_pks)
            _SCHEMA_TRIGGER_TARGET_KINDS.clear()
            for k, pairs in trig_target_kinds.items():
                _SCHEMA_TRIGGER_TARGET_KINDS[k] = sorted(pairs, key=lambda x: (x[0], x[1] or ""))
            _SCHEMA_META_LOADED = True
        finally:
            conn.close()


def _expand_trigger_written_tables(written_tables: Sequence[str]) -> Set[str]:
    """Return written_tables union any tables modified by SQLite triggers on those tables."""
    if not written_tables:
        return set()
    _ensure_schema_metadata()
    out = set(written_tables)
    frontier = list(written_tables)
    while frontier:
        t = frontier.pop()
        for ev_op in ("INSERT", "UPDATE", "DELETE"):
            for tgt, _kind in _SCHEMA_TRIGGER_TARGET_KINDS.get((t, ev_op), ()):
                if tgt not in out:
                    out.add(tgt)
                    frontier.append(tgt)
    return out

# Filename -> relative path cache for ultra-fast stack walking
_REL_PATH_CACHE: Dict[str, Optional[str]] = {}
_REPO_PREFIX_LEN = len(REPO_ROOT) + 1


def _get_product_rel(filename: str) -> Optional[str]:
    cached = _REL_PATH_CACHE.get(filename)
    if cached is not None or filename in _REL_PATH_CACHE:
        return cached
    if filename.startswith(_PRODUCT_PREFIXES):
        rel = filename[_REPO_PREFIX_LEN:]
    else:
        rel = None
    _REL_PATH_CACHE[filename] = rel
    return rel


def _fast_classify_sql(sql: str) -> str:
    """Fast SQL classifier executed BEFORE any expensive regex normalization."""
    s = sql.lstrip()
    if not s:
        return "TRIGGER_OR_BLANK"
    if s.startswith("--") or s.startswith("/*"):
        # Strip comments to detect trigger comment-only/blank statements immediately
        s = _RE_BLOCK_COMMENT.sub(" ", s)
        s = _RE_LINE_COMMENT.sub(" ", s).lstrip()
        if not s:
            return "TRIGGER_OR_BLANK"
    # Extract first token
    head = s[:36].upper()
    if head.startswith("SELECT"):
        return "SELECT"
    if head.startswith("INSERT") or head.startswith("REPLACE"):
        return "INSERT"
    if head.startswith("UPDATE"):
        return "UPDATE"
    if head.startswith("DELETE"):
        return "DELETE"
    if head.startswith("WITH"):
        up = s.upper()
        if " INSERT " in up or "\nINSERT " in up:
            return "INSERT"
        if " UPDATE " in up or "\nUPDATE " in up:
            return "UPDATE"
        if " DELETE " in up or "\nDELETE " in up:
            return "DELETE"
        return "SELECT"
    if head.startswith(("BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE")):
        return "TX"
    if head.startswith("PRAGMA"):
        return "PRAGMA"
    if head.startswith(("CREATE", "ALTER", "DROP", "VACUUM", "ANALYZE", "REINDEX", "ATTACH", "DETACH")):
        return "DDL"
    if head.startswith("EXPLAIN"):
        return "EXPLAIN"
    return "OTHER"


def _normalize_sql(sql: str) -> str:
    s = _RE_BLOCK_COMMENT.sub(" ", sql)
    s = _RE_LINE_COMMENT.sub(" ", s)
    s = _RE_STR_LIT.sub("?", s)
    s = _RE_NAMED_PARAM.sub("?", s)
    s = _RE_NUM_LIT.sub("?", s)
    s = _RE_WS.sub(" ", s).strip()
    s = _RE_IN_LIST.sub("IN (?*)", s)
    s = _RE_VALUES_LIST.sub("VALUES (?*)", s)
    return s


def _extract_tables(op_type: str, sql: str) -> Tuple[List[str], List[str]]:
    written: List[str] = []
    read: List[str] = []
    if op_type == "INSERT":
        for m in _RE_INSERT_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in written:
                written.append(t)
        for m in _RE_READ_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in read:
                read.append(t)
    elif op_type == "UPDATE":
        for m in _RE_UPDATE_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in written:
                written.append(t)
        for m in _RE_READ_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in read:
                read.append(t)
    elif op_type == "DELETE":
        for m in _RE_DELETE_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in written:
                written.append(t)
    elif op_type == "SELECT":
        for m in _RE_READ_TBL.finditer(sql):
            t = m.group(1)
            if t.upper() not in _SQL_KW_SKIP and t not in read:
                read.append(t)
    return written, read


def _canonical_params_sig(params: Any, fallback_raw_sql: Optional[str] = None) -> str:
    """Full typed parameter hash with NO 120-char truncation and NO 64-param cap."""
    if fallback_raw_sql is not None:
        return hashlib.sha256(fallback_raw_sql.encode("utf-8", errors="replace")).hexdigest()[:24]
    if params is None:
        return "none"
    try:
        if isinstance(params, dict):
            parts = tuple((str(k), type(v).__name__, repr(v)) for k, v in sorted(params.items()))
        elif isinstance(params, (list, tuple)):
            parts = tuple((type(v).__name__, repr(v)) for v in params)
        else:
            parts = ((type(params).__name__, repr(params)),)
        raw = repr(parts)
    except Exception:
        raw = repr(type(params))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _exact_sql_hash(raw_sql: str) -> str:
    """Exact raw SQL hash preserving inline string/numeric literals, whitespace inside quotes, and ORDER BY 1/2."""
    return hashlib.sha256(raw_sql.strip().encode("utf-8", errors="replace")).hexdigest()[:24]


_RE_INSERT_COLS = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+[A-Z]+)?|REPLACE)\s+INTO\s+[\"`\[]?[A-Za-z_][A-Za-z0-9_]*[\"`\]]?\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)",
    re.IGNORECASE | re.DOTALL,
)
_RE_COL_EQ_PARAM = re.compile(
    r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?[\"`\[]?([A-Za-z_][A-Za-z0-9_]*)[\"`\]]?\s*=\s*(\?|:[A-Za-z_][A-Za-z0-9_]*|'[^']*'|(?<![A-Za-z0-9_])-?\d+(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)


def _encode_key_val(v: Any) -> Optional[str]:
    if isinstance(v, bool) or v is None or v == "":
        return None
    if isinstance(v, int):
        return f"i:{v}"
    if isinstance(v, str) and len(v) <= 120:
        return f"s:{v}"
    return None


def _extract_col_bound_keys(
    op: str,
    raw_sql: str,
    params: Any,
    lastrowid: Optional[int] = None,
    written_tables: Optional[Sequence[str]] = None,
) -> Dict[str, Set[str]]:
    """Extract column-bound key predicates `{col_lower: {typed_val, ...}}` for accurate PK/col matching."""
    col_keys: Dict[str, Set[str]] = defaultdict(set)

    if op == "INSERT":
        if isinstance(lastrowid, int) and lastrowid > 0:
            _ensure_schema_metadata()
            pk_col = "id"
            if written_tables:
                pk_col = _SCHEMA_SINGLE_INT_PK.get(written_tables[0], "id")
            col_keys[pk_col].add(f"i:{lastrowid}")
            if pk_col != "id":
                col_keys["id"].add(f"i:{lastrowid}")
        m = _RE_INSERT_COLS.search(raw_sql)
        if m:
            cols = [c.strip().strip('"`[]').lower() for c in m.group(1).split(",")]
            val_exprs = [v.strip() for v in m.group(2).split(",")]
            if len(cols) == len(val_exprs):
                pos_idx = 0
                for col, vexpr in zip(cols, val_exprs):
                    val = None
                    if vexpr == "?":
                        if isinstance(params, (list, tuple)) and pos_idx < len(params):
                            val = params[pos_idx]
                        pos_idx += 1
                    elif vexpr.startswith(":"):
                        if isinstance(params, dict):
                            val = params.get(vexpr[1:])
                    elif len(vexpr) >= 2 and vexpr[0] == "'" and vexpr[-1] == "'":
                        val = vexpr[1:-1].replace("''", "'")
                    elif re.fullmatch(r"-?\d+", vexpr):
                        try:
                            val = int(vexpr)
                        except ValueError:
                            val = None
                    tok = _encode_key_val(val)
                    if tok is not None:
                        col_keys[col].add(tok)
        return dict(col_keys)

    # For SELECT and UPDATE, extract equality predicates from WHERE clause
    # Match the LAST top-level WHERE (or iterate all WHERE clauses safely) so trailing predicates like `WHERE o.id=?` are NEVER dropped!
    wm = _RE_WHERE_LIT.search(raw_sql)
    if not wm:
        return {}
    where_start = wm.start()
    where_clause = wm.group(0)
    # Strip string literals before counting '?' preceding WHERE so literals containing '?' never skew param offsets
    prefix_no_str = _RE_STR_LIT.sub("''", raw_sql[:where_start])
    q_before = prefix_no_str.count("?")
    q_offset = q_before
    pos_cursor = 0
    for m in _RE_COL_EQ_PARAM.finditer(where_clause):
        # Advance positional index by any '?' between previous match end and this match start
        seg_no_str = _RE_STR_LIT.sub("''", where_clause[pos_cursor:m.start()])
        q_offset += seg_no_str.count("?")
        pos_cursor = m.end()
        col = m.group(1).lower()
        rhs = m.group(2)
        val = None
        if rhs == "?":
            if isinstance(params, (list, tuple)) and q_offset < len(params):
                val = params[q_offset]
            q_offset += 1
        elif rhs.startswith(":"):
            if isinstance(params, dict):
                val = params.get(rhs[1:])
        elif len(rhs) >= 2 and rhs[0] == "'" and rhs[-1] == "'":
            val = rhs[1:-1].replace("''", "'")
        elif re.fullmatch(r"-?\d+", rhs):
            try:
                val = int(rhs)
            except ValueError:
                val = None
        tok = _encode_key_val(val)
        if tok is not None:
            col_keys[col].add(tok)
    return dict(col_keys)


def _split_callsite(cs: str) -> Tuple[str, int]:
    """Split 'path/to/file.py:123:func_name' into (file, line)."""
    if not cs:
        return "", 0
    parts = cs.split(":")
    if len(parts) >= 2:
        try:
            return parts[0], int(parts[1])
        except ValueError:
            return parts[0], 0
    return cs, 0


def _resolve_conn_db_id(conn: sqlite3.Connection) -> str:
    """Resolve physical DB identifier (canonical file path or ':memory:@<id>')."""
    cached = getattr(conn, "_v5_db_id", None)
    if cached:
        return cached
    cid = id(conn)
    db_id = f":memory:@{cid}"
    try:
        # Suppress trace during PRAGMA database_list
        prev_d = getattr(conn, "_v5_direct_exec_depth", 0)
        try:
            conn._v5_direct_exec_depth = prev_d + 1
            rows = sqlite3.Connection.execute(conn, "PRAGMA database_list").fetchall()
        finally:
            try:
                conn._v5_direct_exec_depth = prev_d
            except Exception:
                pass
        for row in rows:
            if len(row) >= 3 and str(row[1]) == "main":
                fname = str(row[2] or "").strip()
                if fname and fname != ":memory:":
                    db_id = os.path.realpath(fname)
                break
    except Exception:
        pass
    try:
        conn._v5_db_id = db_id
    except Exception:
        pass
    return db_id


def _clone_sample_params(params: Any) -> Any:
    if params is None:
        return None
    if isinstance(params, dict):
        return {
            str(k): (v if isinstance(v, (int, float, str, bytes, type(None))) else str(v))
            for k, v in params.items()
        }
    if isinstance(params, (list, tuple)):
        return [
            (v if isinstance(v, (int, float, str, bytes, type(None))) else str(v))
            for v in params
        ]
    return None


def _capture_full_product_stack(skip_frames: int = 2) -> Tuple[Tuple[str, ...], str]:
    """Walk entire Python stack and return (full_stack_entry_to_leaf, leaf_callsite).

    `full_stack_entry_to_leaf` contains ALL `core/`, `data/`, `web/` frames ordered
    from outermost entry -> ... -> innermost product leaf (excluding BaseRepository
    boilerplate unless BaseRepository is the only product frame).
    """
    frames_leaf_to_entry: List[str] = []
    base_repo_frame: Optional[str] = None
    try:
        f = sys._getframe(skip_frames)
    except ValueError:
        return (), ""
    while f is not None:
        fn = f.f_code.co_filename
        rel = _get_product_rel(fn)
        if rel is not None:
            loc = f"{rel}:{f.f_lineno}:{f.f_code.co_name}"
            if fn.endswith(_BASE_REPO_SUFFIX):
                if base_repo_frame is None:
                    base_repo_frame = loc
            else:
                frames_leaf_to_entry.append(loc)
        f = f.f_back
    if not frames_leaf_to_entry:
        if base_repo_frame is not None:
            return (base_repo_frame,), base_repo_frame
        return (), ""
    leaf = frames_leaf_to_entry[0]
    frames_leaf_to_entry.reverse()
    return tuple(frames_leaf_to_entry), leaf


def _inspect_io_immediate_caller(skip_frames: int = 3) -> Tuple[Optional[str], Tuple[str, ...]]:
    """For tx_file_io: check if the immediate non-stdlib/non-wrapper caller is in core/data/web.

    Returns (leaf_product_frame_or_None, full_product_stack_entry_to_leaf).
    Excludes logging handlers, coverage internals, pytest internals, and this plugin.
    Does NOT filter by file path prefix (/tmp/ or /var/folders/ are NOT ignored!).
    """
    try:
        f = sys._getframe(skip_frames)
    except ValueError:
        return None, ()

    immediate_prod: Optional[str] = None
    found_boundary = False
    prod_frames: List[str] = []

    while f is not None:
        fn = f.f_code.co_filename
        # Skip our own plugin
        if fn == _THIS_FILE:
            f = f.f_back
            continue
        # Check if inside logging stdlib or app_logger
        if "/logging/" in fn or fn.endswith("/logging/__init__.py"):
            return None, ()
        # Check if inside coverage or pytest internals
        if "/site-packages/coverage/" in fn or "/site-packages/_pytest/" in fn or "/site-packages/pluggy/" in fn:
            if not found_boundary:
                return None, ()
            f = f.f_back
            continue
        rel = _get_product_rel(fn)
        if rel is not None:
            loc = f"{rel}:{f.f_lineno}:{f.f_code.co_name}"
            if not found_boundary:
                found_boundary = True
                immediate_prod = loc
            prod_frames.append(loc)
        elif fn.startswith(_TEST_PREFIX):
            # If test code directly called open/os.replace before any product frame, skip!
            if not found_boundary:
                return None, ()
        f = f.f_back

    if immediate_prod is None:
        return None, ()
    prod_frames.reverse()
    return immediate_prod, tuple(prod_frames)


def _classify_caller_frame(skip_frames: int = 2) -> Tuple[str, str]:
    """Return (caller_kind, caller_loc) for AST __code__ probe."""
    try:
        f = sys._getframe(skip_frames)
    except ValueError:
        return "other_frame", "<unknown>"
    while f is not None:
        fn = f.f_code.co_filename
        if fn == _THIS_FILE:
            f = f.f_back
            continue
        rel = _get_product_rel(fn)
        if rel is not None:
            return "prod_frame", f"{rel}:{f.f_lineno}:{f.f_code.co_name}"
        if fn.startswith(_TEST_PREFIX):
            return "test_frame", f"{fn[_REPO_PREFIX_LEN:]}:{f.f_lineno}:{f.f_code.co_name}"
        # Skip stdlib wrappers like functools/contextlib if needed, or return other
        if "/lib/python" in fn or "/site-packages/" in fn:
            f = f.f_back
            continue
        return "other_frame", f"{os.path.basename(fn)}:{f.f_lineno}:{f.f_code.co_name}"
    return "other_frame", "<top>"


def _classify_runtime_value(val: Any) -> str:
    if val is None:
        return "None"
    if isinstance(val, unittest.mock.Base) or type(val).__module__.startswith("unittest.mock"):
        return f"mock:{type(val).__name__}"
    t = type(val)
    mod_name = getattr(t, "__module__", "") or ""
    if mod_name.startswith("tests.") or mod_name.startswith("test_"):
        return f"test_class:{mod_name}.{t.__qualname__}"
    mod = sys.modules.get(mod_name)
    mfile = getattr(mod, "__file__", "") or ""
    if mfile.startswith(_TEST_PREFIX):
        return f"test_class:{mod_name}.{t.__qualname__}"
    if mod_name == "builtins":
        return f"prod_type:{t.__name__}"
    return f"prod_type:{mod_name}.{t.__qualname__}"


# =====================================================================
# Per-Connection Transaction State & Per-Scope Ledger State
# =====================================================================
class _ConnTxState:
    __slots__ = (
        "conn_id",
        "db_id",
        "tx_id",
        "tx_start_ts",
        "tx_lock_acquired_ts",
        "begin_immediate_wait_ms",
        "last_stmt_ts",
        "is_write_tx",
        "has_lock_upgrade",
        "has_prod_frame",
        "fixture_involved",
        "tx_begin_sql",
        "tx_test_id",
        "tx_op_scope_id",
        "tx_sql_count",
        "tx_callsites",
        "tx_first_stack_id",
        "tx_tables_written",
        "write_log",
        "sp_marks",
    )

    def __init__(self, conn_id: int, db_id: str = "") -> None:
        self.conn_id = conn_id
        self.db_id = db_id or f":memory:@{conn_id}"
        self.tx_id: Optional[int] = None
        self.tx_start_ts: float = 0.0
        self.tx_lock_acquired_ts: float = 0.0
        self.begin_immediate_wait_ms: float = 0.0
        self.last_stmt_ts: float = 0.0
        self.is_write_tx: bool = False
        self.has_lock_upgrade: bool = False
        self.has_prod_frame: bool = False
        self.fixture_involved: bool = False
        self.tx_begin_sql: str = ""
        self.tx_test_id: str = ""
        self.tx_op_scope_id: str = ""
        self.tx_sql_count: int = 0
        self.tx_callsites: Counter = Counter()
        self.tx_first_stack_id: int = -1
        self.tx_tables_written: Set[str] = set()
        # List of dicts: {table, write_op, write_cs, write_stack_id, write_sql_norm, col_keys}
        self.write_log: List[Dict[str, Any]] = []
        # List of (sp_name_lower, write_log_len_at_sp)
        self.sp_marks: List[Tuple[str, int]] = []

    def reset(self) -> None:
        self.tx_id = None
        self.tx_start_ts = 0.0
        self.tx_lock_acquired_ts = 0.0
        self.begin_immediate_wait_ms = 0.0
        self.last_stmt_ts = 0.0
        self.is_write_tx = False
        self.has_lock_upgrade = False
        self.has_prod_frame = False
        self.fixture_involved = False
        self.tx_begin_sql = ""
        self.tx_test_id = ""
        self.tx_op_scope_id = ""
        self.tx_sql_count = 0
        self.tx_callsites.clear()
        self.tx_first_stack_id = -1
        self.tx_tables_written.clear()
        self.write_log.clear()
        self.sp_marks.clear()


class _ScopeTracker:
    """Tracks SQL events inside one real HTTP request (req#) OR one physical tx (tx#)."""
    __slots__ = (
        "scope_key",
        "is_http_req",
        "req_id",
        "test_id",
        "http_method",
        "http_path",
        "http_endpoint",
        "event_seq",
        "table_write_seq",
        "lock_upgrade_seq",
        "seen_selects",
        "n1_groups",
        "read_events",
        "last_write_seq",
        "has_any_write",
        "_write_seqs",
    )

    def __init__(
        self,
        scope_key: str,
        is_http_req: bool,
        req_id: Optional[int],
        test_id: str,
        http_method: str = "",
        http_path: str = "",
        http_endpoint: str = "",
    ) -> None:
        self.scope_key = scope_key
        self.is_http_req = is_http_req
        self.req_id = req_id
        self.test_id = test_id
        self.http_method = http_method
        self.http_path = http_path
        self.http_endpoint = http_endpoint
        self.event_seq: int = 0
        self.table_write_seq: Dict[str, int] = {}
        self.lock_upgrade_seq: int = 0
        # (db_id, conn_id, exact_sql_hash, exact_params_sig) -> dict
        self.seen_selects: Dict[Tuple[str, int, str, str], Dict[str, Any]] = {}
        # (leaf_cs, sql_norm) -> dict
        self.n1_groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # For cross-snapshot tear (HTTP requests only):
        # list of (seq, boundary_id, is_explicit_tx, tables, leaf_cs, stack_id, sql_norm, db_id, conn_id, db_commit_ver)
        self.read_events: List[Tuple[int, str, bool, Tuple[str, ...], str, int, str, str, int, int]] = []
        self.last_write_seq: int = -1
        self.has_any_write: bool = False
        self._write_seqs: List[int] = []


# =====================================================================
# Global V5 Ledger State
# =====================================================================
class _V5LedgerState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tls = threading.local()
        self.active = False
        self.current_test: str = "<session>"
        self.current_phase: str = "session"
        self.started_at: float = time.time()

        self.tests_collected: int = 0
        self.tests_selected: int = 0
        self.tests_deselected: int = 0
        self.raw_args_exact_files: bool = False
        self.no_filter_flags: bool = False
        self.selected_per_file: Counter = Counter()
        self.executed_per_file: Counter = Counter()
        self.executed_test_files: Set[str] = set()
        self.tests_run: int = 0
        self.tests_passed: int = 0
        self.tests_failed: int = 0
        self.tests_skipped: int = 0

        # Monotonic IDs
        self._req_counter: int = 0
        self._tx_counter: int = 0
        self._autocommit_seq: int = 0

        # Stack interning
        self.stack_to_id: Dict[Tuple[str, ...], int] = {}
        self.id_to_stack: List[List[str]] = []

        # Live sqlite3 connections & tx states
        self.conns: Dict[int, weakref.ref] = {}
        self.conn_tx: Dict[int, _ConnTxState] = {}
        # Per-physical-DB commit counter: db_id -> list of (commit_seq, committing_conn_id, tables_written_frozenset)
        self.db_commit_seq: Dict[str, int] = defaultdict(int)
        self.db_commit_log: Dict[str, List[Tuple[int, int, FrozenSet[str]]]] = defaultdict(list)  # type: ignore[name-defined]
        # Track connections touched by each HTTP request
        self.req_conns: Dict[int, List[int]] = defaultdict(list)

        # Active scope trackers: scope_key -> _ScopeTracker
        self.active_scopes: Dict[str, _ScopeTracker] = {}
        self.req_meta: Dict[int, Dict[str, str]] = {}

        # Volume counters (cleanly separating business SQL vs filtered noise!)
        self.raw_trace_events: int = 0
        self.filtered_counts: Counter = Counter()
        self.business_sql_total: int = 0
        self.business_by_op: Counter = Counter()
        self.business_by_via: Counter = Counter()
        self.business_by_scope_kind: Counter = Counter()

        # Distinct normalized business SQL corpus
        self.sql_corpus: Dict[str, Dict[str, Any]] = {}

        # Aggregated findings across finished scopes/txs
        self.dup_true_agg: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.dup_legit_agg: Dict[Tuple[str, Tuple[str, ...], str], Dict[str, Any]] = {}
        self.dup_autocommit_reread_cues: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.dup_true_raw_events: int = 0
        self.dup_legit_raw_events: int = 0
        self.dup_autocommit_reread_raw_events: int = 0

        self.n1_select_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.n1_dml_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.bulk_executemany_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}

        self.tear_confirmed_agg: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.tear_candidates_agg: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.tear_explicit_agg: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.tear_unwrapped_agg: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
        self.tear_legit_protocol_agg: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

        self.tx_wr_key_matched: Dict[Tuple[str, str, str, int, str, int, str, str], Dict[str, Any]] = {}
        self.tx_wr_group_col_cues: Dict[Tuple[str, str, int, str, int, str], Dict[str, Any]] = {}
        self.tx_wr_table_only: Dict[Tuple[str, str, int, str, int], Dict[str, Any]] = {}
        self.savepoint_evicted_writes: int = 0

        self.tx_file_io: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

        # Write transaction lock-hold duration records (pure prod vs fixture-involved vs excluded session_end/non-prod)
        self.write_tx_records: List[Dict[str, Any]] = []
        self.fixture_involved_write_tx_records: List[Dict[str, Any]] = []
        self.excluded_write_tx_records: List[Dict[str, Any]] = []
        self.write_tx_by_callsite: Dict[str, Dict[str, Any]] = {}

        # Per-test empirical classification tracking
        # nodeid -> {cov_ctx_candidates, executed_base_repo_sql, prod_sql_count, call_phase_prod_sql, used_http_request, http_req_count, passed_mock_arg_count, mock_arg_names, outcome}
        self.test_records: Dict[str, Dict[str, Any]] = {}

        # AST __code__ probe data
        self.ast_probe_setup_log: List[Dict[str, Any]] = []
        # site_id -> metadata
        self.ast_probe_sites: Dict[str, Dict[str, Any]] = {}
        # site_id -> runtime stats
        self.ast_probe_param_stats: Dict[str, Dict[str, Any]] = {}
        self.ast_probe_guard_stats: Dict[str, Dict[str, Any]] = {}
        self.ast_probe_ternary_stats: Dict[str, Dict[str, Any]] = {}
        self.ast_probe_except_stats: Dict[str, Dict[str, Any]] = {}

    def intern_stack(self, stack_tuple: Tuple[str, ...]) -> int:
        if not stack_tuple:
            return -1
        sid = self.stack_to_id.get(stack_tuple)
        if sid is None:
            sid = len(self.id_to_stack)
            self.stack_to_id[stack_tuple] = sid
            self.id_to_stack.append(list(stack_tuple))
        return sid

    def next_req_id(self) -> int:
        with self.lock:
            self._req_counter += 1
            return self._req_counter

    def next_tx_id(self) -> int:
        self._tx_counter += 1
        return self._tx_counter

    def in_base_repo_depth(self) -> int:
        return getattr(self.tls, "base_repo_depth", 0)

    def push_base_repo(self) -> None:
        self.tls.base_repo_depth = getattr(self.tls, "base_repo_depth", 0) + 1

    def pop_base_repo(self) -> None:
        self.tls.base_repo_depth = max(0, getattr(self.tls, "base_repo_depth", 0) - 1)

    def in_io_hook(self) -> bool:
        return bool(getattr(self.tls, "in_io_hook", False))

    def set_io_hook(self, flag: bool) -> None:
        self.tls.in_io_hook = flag

    def get_flask_req_stack(self) -> List[int]:
        stk = getattr(self.tls, "flask_req_stack", None)
        if stk is None:
            stk = []
            self.tls.flask_req_stack = stk
        return stk

    def current_http_req_id(self) -> Optional[int]:
        # 1. Check WSGI RequestFrame first (covers post-teardown response iteration & close!)
        if _CURRENT_LIFECYCLE_FRAME_FN is not None:
            frame = _CURRENT_LIFECYCLE_FRAME_FN()
            if frame is not None:
                rid = getattr(frame, "_v5_req_id", None)
                if rid is None:
                    rid = self.next_req_id()
                    frame._v5_req_id = rid
                return rid
        # 2. Fallback to Flask request_started stack (covers standalone Flask(...) blueprint tests!)
        stk = self.get_flask_req_stack()
        if stk:
            return stk[-1]
        return None

    def register_conn(self, conn: sqlite3.Connection) -> None:
        cid = id(conn)
        try:
            def _cleanup(_ref, _cid=cid):
                self.conns.pop(_cid, None)
                self.conn_tx.pop(_cid, None)
            ref = weakref.ref(conn, _cleanup)
            self.conns[cid] = ref
        except TypeError:
            pass

    def _get_conn_state(self, cid: int, conn: Optional[sqlite3.Connection] = None) -> _ConnTxState:
        st = self.conn_tx.get(cid)
        if st is None:
            db_id = _resolve_conn_db_id(conn) if conn is not None else f":memory:@{cid}"
            st = _ConnTxState(cid, db_id=db_id)
            self.conn_tx[cid] = st
        elif conn is not None and st.db_id.startswith(":memory:@"):
            db_id = _resolve_conn_db_id(conn)
            if not db_id.startswith(":memory:@"):
                st.db_id = db_id
        return st

    def active_tx_summary(self) -> Optional[Dict[str, Any]]:
        """Return info about the active SQLite transaction belonging to the current request/thread/test.

        NEVER attaches file I/O to a leaked connection from another test or unrelated request!
        """
        req_id = self.current_http_req_id()
        cur_test = self.current_test
        cur_scope = f"{cur_test}::req#{req_id}" if req_id is not None else f"{cur_test}::direct"

        # Candidate connection IDs in strict priority order:
        # 1. Connections touched by the current HTTP request
        # 2. Last connection touched by the current thread
        # 3. Other tracked connections whose open tx belongs to the current test & scope
        candidate_cids: List[int] = []
        if req_id is not None:
            for cid in reversed(self.req_conns.get(req_id, [])):
                if cid not in candidate_cids:
                    candidate_cids.append(cid)
        last_cid = getattr(self.tls, "last_conn_id", None)
        if last_cid is not None and last_cid not in candidate_cids:
            candidate_cids.append(last_cid)
        for cid, st in list(self.conn_tx.items()):
            if st.tx_id is not None and st.tx_test_id == cur_test and cid not in candidate_cids:
                candidate_cids.append(cid)

        for cid in candidate_cids:
            ref = self.conns.get(cid)
            if ref is None:
                continue
            c = ref()
            if c is None:
                continue
            st = self.conn_tx.get(cid)
            if st is None or st.tx_id is None:
                continue
            # Require scope/test ownership match so leaked connections from earlier tests never hijack I/O
            if st.tx_test_id and st.tx_test_id != cur_test:
                continue
            if req_id is not None and st.tx_op_scope_id and st.tx_op_scope_id != cur_scope:
                continue
            try:
                if c.in_transaction:
                    return {
                        "conn_id": cid,
                        "db_id": st.db_id,
                        "tx_id": st.tx_id,
                        "is_write_tx": st.is_write_tx,
                        "op_scope_id": st.tx_op_scope_id,
                        "tx_tables_written": sorted(st.tx_tables_written),
                        "tx_top_callsite": st.tx_callsites.most_common(1)[0][0] if st.tx_callsites else "",
                    }
            except sqlite3.Error:
                pass
        return None

    def _ensure_test_record(self, nodeid: str) -> Dict[str, Any]:
        rec = self.test_records.get(nodeid)
        if rec is None:
            rec = {
                "nodeid": nodeid,
                "cov_context_key": "",
                "executed_base_repo_sql": False,
                "executed_call_phase_prod_sql": False,
                "prod_sql_count": 0,
                "call_phase_prod_sql": 0,
                "used_http_request": False,
                "http_req_count": 0,
                "call_phase_http_req_count": 0,
                "passed_mock_arg_count": 0,
                "mock_arg_names": [],
                "outcome": "unknown",
            }
            self.test_records[nodeid] = rec
        return rec

    def _finalize_scope(self, scope: _ScopeTracker) -> None:
        """Flush a completed HTTP request or physical tx scope into aggregated ledgers."""
        # 1. N+1 varying params (separated by SELECT vs DML)
        for (leaf_cs, sql_norm), g in scope.n1_groups.items():
            cnt = g["count"]
            dparams = len(g["params_sigs"])
            if cnt >= 3 and dparams >= 3:
                target_agg = self.n1_select_agg if g["op"] == "SELECT" else self.n1_dml_agg
                key = (leaf_cs, sql_norm)
                rec = target_agg.get(key)
                if rec is None:
                    rec = {
                        "callsite": leaf_cs,
                        "op": g["op"],
                        "via": g["via"],
                        "sql_norm": sql_norm[:500],
                        "raw_sql_sample": g["raw_sql_sample"],
                        "full_stack_id": g["stack_id"],
                        "stack_ids": [],
                        "max_count_in_scope": 0,
                        "max_distinct_params_in_scope": 0,
                        "total_executions": 0,
                        "scope_count": 0,
                        "http_scope_count": 0,
                        "tx_scope_count": 0,
                        "sample_scopes": [],
                    }
                    target_agg[key] = rec
                for sid in g.get("stack_ids", ()):
                    if sid >= 0 and sid not in rec["stack_ids"] and len(rec["stack_ids"]) < 50:
                        rec["stack_ids"].append(sid)
                rec["scope_count"] += 1
                if scope.is_http_req:
                    rec["http_scope_count"] += 1
                else:
                    rec["tx_scope_count"] += 1
                rec["total_executions"] += cnt
                if cnt > rec["max_count_in_scope"]:
                    rec["max_count_in_scope"] = cnt
                    rec["max_distinct_params_in_scope"] = dparams
                if len(rec["sample_scopes"]) < 5:
                    rec["sample_scopes"].append({
                        "scope": scope.scope_key,
                        "http": f"{scope.http_method} {scope.http_path}".strip() if scope.is_http_req else "",
                        "count": cnt,
                        "distinct_params": dparams,
                    })

        # 2. Cross-snapshot tear handled in _finalize_http_request_tear

    def _finalize_http_request_tear(self, scope: _ScopeTracker, write_seqs: List[int]) -> None:
        """Analyze HTTP request cross-snapshot reads with strict DB, table-overlap, intervening-commit,
        and protocol-step verification (NO hardcoded URL-path exemption bypass!).
        """
        if not scope.is_http_req or len(scope.read_events) < 2:
            return

        endpoint_norm = (scope.http_endpoint or scope.http_path or "").strip()
        method_up = (scope.http_method or "").upper()

        # Partition read_events into segments between writes in this same request
        segments: List[List[Tuple[int, str, bool, Tuple[str, ...], str, int, str, str, int, int]]] = []
        cur_seg: List[Tuple[int, str, bool, Tuple[str, ...], str, int, str, str, int, int]] = []
        w_idx = 0
        w_len = len(write_seqs)
        for ev in scope.read_events:
            seq = ev[0]
            while w_idx < w_len and write_seqs[w_idx] < seq:
                if cur_seg:
                    segments.append(cur_seg)
                    cur_seg = []
                w_idx += 1
            cur_seg.append(ev)
        if cur_seg:
            segments.append(cur_seg)

        # Deduplicate per request so a single request never inflates request_count multiple times
        counted_keys_in_req: Set[Tuple[str, Any]] = set()

        for seg in segments:
            if len(seg) < 2:
                continue
            # Filter to reads touching real tables and group strictly by physical DB identifier!
            by_db: Dict[str, List[Tuple[int, str, bool, Tuple[str, ...], str, int, str, str, int, int]]] = defaultdict(list)
            for ev in seg:
                if ev[3]:
                    by_db[ev[7]].append(ev)

            for db_id, biz_reads in by_db.items():
                if len(biz_reads) < 2:
                    continue
                explicit_tx_ids = sorted({ev[1] for ev in biz_reads if ev[2]})
                all_boundaries: List[str] = []
                seen_b: Set[str] = set()
                for ev in biz_reads:
                    if ev[1] not in seen_b:
                        seen_b.add(ev[1])
                        all_boundaries.append(ev[1])
                if len(all_boundaries) < 2:
                    continue

                by_boundary: Dict[str, Dict[str, Any]] = {}
                for _seq, bid, is_exp, tbls, leaf_cs, sid, _sql_n, _db, ev_cid, ev_cver in biz_reads:
                    binfo = by_boundary.setdefault(
                        bid,
                        {
                            "is_explicit_tx": is_exp,
                            "tables": set(),
                            "callsites": [],
                            "stack_ids": [],
                            "conn_ids": set(),
                            "min_commit_ver": ev_cver,
                            "max_commit_ver": ev_cver,
                        },
                    )
                    binfo["tables"].update(tbls)
                    binfo["conn_ids"].add(ev_cid)
                    if ev_cver < binfo["min_commit_ver"]:
                        binfo["min_commit_ver"] = ev_cver
                    if ev_cver > binfo["max_commit_ver"]:
                        binfo["max_commit_ver"] = ev_cver
                    if leaf_cs not in binfo["callsites"] and len(binfo["callsites"]) < 5:
                        binfo["callsites"].append(leaf_cs)
                        binfo["stack_ids"].append(sid)

                # Compute table overlap across distinct boundaries (NEVER flag two unrelated tables with 0 overlap!)
                boundary_table_sets = [by_boundary[bid]["tables"] for bid in all_boundaries]
                all_read_tables = set().union(*boundary_table_sets) if boundary_table_sets else set()
                overlapping_tables: Set[str] = set()
                for i in range(len(boundary_table_sets)):
                    for j in range(i + 1, len(boundary_table_sets)):
                        overlapping_tables.update(boundary_table_sets[i] & boundary_table_sets[j])

                # Check whether another connection committed to the same physical DB between boundaries
                min_ver = min(by_boundary[bid]["min_commit_ver"] for bid in all_boundaries)
                max_ver = max(by_boundary[bid]["max_commit_ver"] for bid in all_boundaries)
                req_cids = {cid for bid in all_boundaries for cid in by_boundary[bid]["conn_ids"]}
                external_intervening_commits = [
                    (cver, ccid, sorted(ctbls))
                    for (cver, ccid, ctbls) in self.db_commit_log.get(db_id, [])
                    if min_ver < cver <= max_ver and ccid not in req_cids
                ]
                external_touching_overlap = [
                    c for c in external_intervening_commits
                    if set(c[2]) & (overlapping_tables or all_read_tables)
                ]

                distinct_callsites = tuple(sorted({ev[4] for ev in biz_reads}))
                all_stack_frames = {
                    fr
                    for ev in biz_reads
                    if 0 <= ev[5] < len(self.id_to_stack)
                    for fr in self.id_to_stack[ev[5]]
                }
                route_key = endpoint_norm or "<unknown>"

                # Protocol negative control classification by VERIFYING ACTUAL PROTOCOL STEPS
                # (NEVER bypass tear detection purely by matching URL route string!)
                verified_protocol_reason: Optional[str] = None
                if (
                    method_up == "POST"
                    and (scope.lock_upgrade_seq > 0 or bool(write_seqs))
                    and not external_touching_overlap
                    and any(
                        ("core/services/workbench/run/jobs.py:" in fr or "command_prefetch.py:" in fr or "core/services/workbench/commands.py:" in fr)
                        for fr in all_stack_frames
                    )
                    and len(explicit_tx_ids) >= 1
                ):
                    verified_protocol_reason = "lock_upgrade_prefetch_verify_protocol"

                if verified_protocol_reason is not None:
                    pk = (method_up or "HTTP", route_key, verified_protocol_reason)
                    if ("legit", pk) not in counted_keys_in_req:
                        counted_keys_in_req.add(("legit", pk))
                        rec = self.tear_legit_protocol_agg.get(pk)
                        if rec is None:
                            rec = {
                                "kind": "legit_protocol_negative_control",
                                "protocol_reason": verified_protocol_reason,
                                "http_method": scope.http_method,
                                "http_endpoint": scope.http_endpoint,
                                "sample_http_path": scope.http_path,
                                "request_count": 0,
                                "distinct_read_callsites": list(distinct_callsites),
                                "sample_tests": [],
                            }
                            self.tear_legit_protocol_agg[pk] = rec
                        rec["request_count"] += 1
                        if len(rec["sample_tests"]) < 5 and scope.test_id not in rec["sample_tests"]:
                            rec["sample_tests"].append(scope.test_id)
                    continue

                # Require overlapping business table set (or external intervening commit on read tables)
                if not overlapping_tables and not external_touching_overlap:
                    continue

                agg_key = (method_up or "HTTP", route_key, distinct_callsites[:6])
                if external_touching_overlap:
                    # Without explicit visible response/consumer inconsistency proof, classify as tear_candidates
                    # (confirmed_cross_snapshot_tear strictly requires proven visible response/consumer inconsistency!)
                    target = self.tear_candidates_agg
                    tear_kind = "intervening_commit_tear_candidate"
                elif len(explicit_tx_ids) >= 2:
                    target = self.tear_explicit_agg
                    tear_kind = "explicit_multi_tx_read_clue"
                else:
                    target = self.tear_unwrapped_agg
                    tear_kind = "unwrapped_multi_snapshot_read_clue"

                if (tear_kind, agg_key) in counted_keys_in_req:
                    continue
                counted_keys_in_req.add((tear_kind, agg_key))

                rec = target.get(agg_key)
                if rec is None:
                    rec = {
                        "kind": tear_kind,
                        "http_method": scope.http_method,
                        "http_endpoint": scope.http_endpoint,
                        "sample_http_path": scope.http_path,
                        "db_id": db_id,
                        "distinct_read_callsites": list(distinct_callsites),
                        "overlapping_tables": sorted(overlapping_tables),
                        "external_intervening_commit_observed": bool(external_touching_overlap),
                        "visible_inconsistency_proven": False,
                        "request_count": 0,
                        "max_boundaries_in_request": 0,
                        "tables_across_boundaries": [],
                        "sample_boundaries": [],
                        "sample_tests": [],
                    }
                    target[agg_key] = rec
                rec["request_count"] += 1
                if len(all_boundaries) > rec["max_boundaries_in_request"]:
                    rec["max_boundaries_in_request"] = len(all_boundaries)
                    all_tbls = sorted({t for b in by_boundary.values() for t in b["tables"]})
                    rec["tables_across_boundaries"] = all_tbls
                    rec["sample_boundaries"] = [
                        {
                            "boundary": bid,
                            "is_explicit_tx": by_boundary[bid]["is_explicit_tx"],
                            "tables": sorted(by_boundary[bid]["tables"]),
                            "callsites": by_boundary[bid]["callsites"],
                            "stack_ids": by_boundary[bid]["stack_ids"],
                        }
                        for bid in all_boundaries[:6]
                    ]
                if len(rec["sample_tests"]) < 5 and scope.test_id not in rec["sample_tests"]:
                    rec["sample_tests"].append(scope.test_id)

    def _finalize_tx(self, st: _ConnTxState, end_ts: float, reason: str) -> None:
        if st.tx_id is None:
            return
        tx_id = st.tx_id
        cid = st.conn_id
        tx_scope_key = f"{st.tx_test_id}::tx#{cid}:{tx_id}"

        # Track cross-connection commits per physical DB for cross-snapshot tear & dup SQL snapshot checks
        if st.is_write_tx and reason in ("COMMIT", "END", "COMMIT_METHOD", "RELEASE"):
            self.db_commit_seq[st.db_id] += 1
            cver = self.db_commit_seq[st.db_id]
            clog = self.db_commit_log[st.db_id]
            expanded_written = _expand_trigger_written_tables(sorted(st.tx_tables_written))
            clog.append((cver, cid, frozenset(expanded_written)))
            if len(clog) > 500:
                del clog[:250]

        # Flush tx-scoped tracker if any (for non-HTTP service-level tx)
        tx_scope = self.active_scopes.pop(tx_scope_key, None)
        if tx_scope is not None:
            self._finalize_scope(tx_scope)

        # Record write transaction lock-hold duration
        if st.is_write_tx and st.tx_start_ts > 0.0:
            dur_ms = max(0.0, (end_ts - st.tx_start_ts) * 1000.0)
            lock_acq_ts = st.tx_lock_acquired_ts if st.tx_lock_acquired_ts > 0.0 else st.tx_start_ts
            hold_after_begin_ms = max(0.0, (end_ts - lock_acq_ts) * 1000.0)
            has_prod = bool(st.has_prod_frame and st.tx_callsites)
            fixture_inv = bool(st.fixture_involved)
            top_cs = st.tx_callsites.most_common(1)[0][0] if st.tx_callsites else "<non-product>"
            top_callsites = [cs for cs, _ in st.tx_callsites.most_common(5)]
            tables_w = sorted(st.tx_tables_written)

            tx_rec = {
                "tx_id": tx_id,
                "db_id": st.db_id,
                "duration_ms": round(dur_ms, 3),
                "tx_elapsed_ms": round(dur_ms, 3),
                "begin_immediate_wait_ms": round(st.begin_immediate_wait_ms, 3),
                "tx_hold_after_begin_ms": round(hold_after_begin_ms, 3),
                "fixture_involved": fixture_inv,
                "sql_count": st.tx_sql_count,
                "tables_written": tables_w,
                "has_prod_frame": has_prod,
                "top_callsite": top_cs,
                "top_callsites": top_callsites,
                "first_stack_id": st.tx_first_stack_id,
                "op_scope_id": st.tx_op_scope_id,
                "test_id": st.tx_test_id,
                "begin_sql": st.tx_begin_sql[:120],
                "end_reason": reason,
            }

            # Exclude `session_end` unclosed leaks, non-product, and fixture-involved transactions from pure production leaderboard!
            if reason == "session_end" or not has_prod:
                tx_rec["exclusion_reason"] = "session_end" if reason == "session_end" else "no_prod_frame"
                self.excluded_write_tx_records.append(tx_rec)
            elif fixture_inv:
                tx_rec["exclusion_reason"] = "fixture_involved"
                self.fixture_involved_write_tx_records.append(tx_rec)
                self.excluded_write_tx_records.append(tx_rec)
            else:
                self.write_tx_records.append(tx_rec)

                # Aggregate by top callsite (pure production finalized transactions only!)
                agg = self.write_tx_by_callsite.get(top_cs)
                if agg is None:
                    agg = {
                        "top_callsite": top_cs,
                        "tx_count": 0,
                        "max_ms": 0.0,
                        "max_begin_wait_ms": 0.0,
                        "total_ms": 0.0,
                        "durations_sample": [],
                        "max_sql_count": 0,
                        "tables_written": set(),
                        "sample_stack_id": st.tx_first_stack_id,
                        "sample_test": st.tx_test_id,
                    }
                    self.write_tx_by_callsite[top_cs] = agg
                agg["tx_count"] += 1
                agg["total_ms"] += dur_ms
                if st.begin_immediate_wait_ms > agg["max_begin_wait_ms"]:
                    agg["max_begin_wait_ms"] = st.begin_immediate_wait_ms
                if len(agg["durations_sample"]) < 500:
                    agg["durations_sample"].append(dur_ms)
                if dur_ms > agg["max_ms"]:
                    agg["max_ms"] = dur_ms
                    agg["sample_test"] = st.tx_test_id
                    agg["sample_stack_id"] = st.tx_first_stack_id
                if st.tx_sql_count > agg["max_sql_count"]:
                    agg["max_sql_count"] = st.tx_sql_count
                agg["tables_written"].update(tables_w)

        st.reset()

    def on_http_request_start(self, req_id: int, method: str, path: str, endpoint: str) -> None:
        with self.lock:
            self.req_meta[req_id] = {"method": method, "path": path, "endpoint": endpoint}
            trec = self._ensure_test_record(self.current_test)
            trec["used_http_request"] = True
            trec["http_req_count"] += 1
            if self.current_phase == "call":
                trec["call_phase_http_req_count"] += 1

    def on_http_request_end(self, req_id: int) -> None:
        with self.lock:
            self.req_meta.pop(req_id, None)
            self.req_conns.pop(req_id, None)
            # Find any active scope for this req_id (could be under current_test)
            to_pop = [k for k, sc in self.active_scopes.items() if sc.req_id == req_id]
            for k in to_pop:
                sc = self.active_scopes.pop(k)
                wseqs = getattr(sc, "_write_seqs", [])
                self._finalize_scope(sc)
                self._finalize_http_request_tear(sc, wseqs)

    def on_conn_commit_or_rollback(self, conn: sqlite3.Connection, action: str) -> None:
        if not self.active:
            return
        now = time.perf_counter()
        cid = id(conn)
        with self.lock:
            st = self.conn_tx.get(cid)
            if st is not None and st.tx_id is not None:
                self._finalize_tx(st, now, action)

    def on_conn_close(self, conn: sqlite3.Connection) -> None:
        """Finalize any open transaction immediately when conn.close() is called (prevents session_end ghost locks)."""
        now = time.perf_counter()
        cid = id(conn)
        with self.lock:
            st = self.conn_tx.pop(cid, None)
            if st is not None and st.tx_id is not None:
                self._finalize_tx(st, now, "close")
            self.conns.pop(cid, None)

    def record_sql(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Any,
        via: str,
        in_tx_before: bool,
        in_tx_after: bool,
        is_many: bool = False,
        many_count: Optional[int] = None,
        stmt_start_ts: Optional[float] = None,
        lastrowid: Optional[int] = None,
    ) -> None:
        if not self.active or not sql or not isinstance(sql, str):
            return
        now = time.perf_counter()
        start_ts = stmt_start_ts if stmt_start_ts is not None else now

        # Fast classification BEFORE any regex normalization!
        op = _fast_classify_sql(sql)
        if op == "TRIGGER_OR_BLANK":
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["trigger_or_blank"] += 1
            return
        if op == "EXPLAIN":
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["explain"] += 1
            return
        if op == "OTHER":
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["other_non_sql"] += 1
            return

        test_id = self.current_test
        phase = self.current_phase
        cid = id(conn)
        db_id = _resolve_conn_db_id(conn)
        self.tls.last_conn_id = cid
        req_id = self.current_http_req_id()
        op_scope_id = f"{test_id}::req#{req_id}" if req_id is not None else f"{test_id}::direct"

        # Handle explicit TX statements
        if op == "TX":
            up = sql.lstrip().upper()
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["tx_control"] += 1
                if req_id is not None and cid not in self.req_conns[req_id]:
                    self.req_conns[req_id].append(cid)
                st = self._get_conn_state(cid, conn)
                if up.startswith("BEGIN"):
                    # Only mark transaction started if BEGIN actually succeeded (never from failed BEGIN IMMEDIATE!)
                    if via != "trace_fallback" and not in_tx_after:
                        self.filtered_counts["failed_tx_begin"] += 1
                        return
                    if st.tx_id is not None:
                        self._finalize_tx(st, start_ts, "implicit_rebegin")
                    st.tx_id = self.next_tx_id()
                    st.tx_start_ts = start_ts
                    st.tx_lock_acquired_ts = now
                    st.last_stmt_ts = now
                    st.tx_begin_sql = sql.strip()[:120]
                    st.tx_test_id = test_id
                    st.tx_op_scope_id = op_scope_id
                    if phase in ("setup", "teardown"):
                        st.fixture_involved = True
                    if "IMMEDIATE" in up or "EXCLUSIVE" in up:
                        st.is_write_tx = True
                        st.has_lock_upgrade = True
                        st.begin_immediate_wait_ms = max(0.0, (now - start_ts) * 1000.0)
                        if req_id is not None:
                            sc = self.active_scopes.get(op_scope_id)
                            if sc is not None:
                                sc.lock_upgrade_seq += 1
                elif up.startswith("SAVEPOINT"):
                    if st.tx_id is None:
                        st.tx_id = self.next_tx_id()
                        st.tx_start_ts = start_ts
                        st.tx_lock_acquired_ts = now
                        st.tx_begin_sql = sql.strip()[:120]
                        st.tx_test_id = test_id
                        st.tx_op_scope_id = op_scope_id
                        if phase in ("setup", "teardown"):
                            st.fixture_involved = True
                    m = _RE_SAVEPOINT_NAME.match(sql)
                    sp_name = m.group(1).lower() if m else f"sp_{len(st.sp_marks)}"
                    st.sp_marks.append((sp_name, len(st.write_log)))
                    st.last_stmt_ts = now
                elif up.startswith("ROLLBACK") and " TO " in up:
                    m = _RE_SAVEPOINT_NAME.match(sql)
                    sp_name = m.group(1).lower() if m else ""
                    if st.sp_marks:
                        match_idx = None
                        for idx in range(len(st.sp_marks) - 1, -1, -1):
                            if not sp_name or st.sp_marks[idx][0] == sp_name:
                                match_idx = idx
                                break
                        if match_idx is not None:
                            cut = st.sp_marks[match_idx][1]
                            evicted = len(st.write_log) - cut
                            if evicted > 0:
                                self.savepoint_evicted_writes += evicted
                            del st.write_log[cut:]
                            del st.sp_marks[match_idx + 1 :]
                    st.last_stmt_ts = now
                elif up.startswith("RELEASE"):
                    m = _RE_SAVEPOINT_NAME.match(sql)
                    sp_name = m.group(1).lower() if m else ""
                    if st.sp_marks:
                        for idx in range(len(st.sp_marks) - 1, -1, -1):
                            if not sp_name or st.sp_marks[idx][0] == sp_name:
                                del st.sp_marks[idx:]
                                break
                    st.last_stmt_ts = now
                    # Outermost savepoint release ends the transaction if SQLite is no longer in_transaction
                    if not in_tx_after and not st.sp_marks and st.tx_id is not None:
                        self._finalize_tx(st, now, "RELEASE")
                elif up.startswith(("COMMIT", "END", "ROLLBACK")):
                    # NEVER finalize or bump commit version if SQLite's transaction is STILL OPEN (e.g., failed deferred FK commit)
                    if via != "trace_fallback" and in_tx_after:
                        self.filtered_counts["tx_still_open_after_stmt"] += 1
                        return
                    if via == "trace_fallback" and in_tx_after:
                        # Pre-execution trace callback fires BEFORE COMMIT/ROLLBACK finishes; never clear state prematurely!
                        self.filtered_counts["trace_tx_end_deferred"] += 1
                        return
                    self._finalize_tx(st, now, up.split()[0])
            return

        # Capture full repo-internal stack
        full_stack, leaf_cs = _capture_full_product_stack(skip_frames=3)
        has_prod_frame = bool(full_stack)

        # Filter DDL / non-product PRAGMA out of business SQL volume!
        if op == "DDL":
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["product_ddl" if has_prod_frame else "test_fixture_ddl"] += 1
            return
        if op == "PRAGMA" and not has_prod_frame:
            with self.lock:
                self.raw_trace_events += 1
                self.filtered_counts["test_fixture_pragma"] += 1
            return

        # Normalized SQL is ONLY for shape grouping / EQP display; NEVER for duplicate-query identity!
        sql_norm = _normalize_sql(sql)
        exact_sql_sig = _exact_sql_hash(sql)
        if via == "trace_fallback":
            params_sig = _canonical_params_sig(None, fallback_raw_sql=sql)
        elif is_many:
            params_sig = _canonical_params_sig(params) + f":many={many_count}"
        else:
            params_sig = _canonical_params_sig(params)

        written_tables, read_tables = _extract_tables(op, sql)
        written_with_triggers = _expand_trigger_written_tables(written_tables) if op in ("INSERT", "UPDATE", "DELETE") else set()
        col_keys = (
            _extract_col_bound_keys(op, sql, params, lastrowid=lastrowid, written_tables=written_tables)
            if op in ("SELECT", "INSERT", "UPDATE")
            else {}
        )
        in_tx = bool(in_tx_before or in_tx_after)

        with self.lock:
            self.raw_trace_events += 1
            self.business_sql_total += 1
            self.business_by_op[op] += 1
            self.business_by_via[via] += 1
            self.business_by_scope_kind["http_request" if req_id is not None else ("product_direct" if has_prod_frame else "test_fixture_dml_or_select")] += 1
            if req_id is not None and cid not in self.req_conns[req_id]:
                self.req_conns[req_id].append(cid)

            stack_id = self.intern_stack(full_stack)

            # Empirical test tracking (strictly track call-phase SQL separately!)
            if test_id != "<session>":
                trec = self._ensure_test_record(test_id)
                if has_prod_frame:
                    trec["executed_base_repo_sql"] = True
                    trec["prod_sql_count"] += 1
                    if phase == "call":
                        trec["call_phase_prod_sql"] += 1
                        trec["executed_call_phase_prod_sql"] = True

            # Physical transaction state transitions
            st = self._get_conn_state(cid, conn)
            if not in_tx_before and st.tx_id is not None:
                self._finalize_tx(st, st.last_stmt_ts or start_ts, "implicit_end")
            if in_tx and st.tx_id is None:
                st.tx_id = self.next_tx_id()
                st.tx_start_ts = start_ts
                st.tx_lock_acquired_ts = start_ts
                st.tx_begin_sql = f"<implicit:{op}>"
                st.tx_test_id = test_id
                st.tx_op_scope_id = op_scope_id

            active_tx_id = st.tx_id if in_tx else None
            if active_tx_id is not None:
                st.last_stmt_ts = now
                st.tx_sql_count += 1
                if has_prod_frame:
                    st.has_prod_frame = True
                else:
                    # Direct SQL from tests/ fixture inside this tx contaminates pure prod lock hold!
                    st.fixture_involved = True
                if phase in ("setup", "teardown"):
                    st.fixture_involved = True
                if leaf_cs:
                    st.tx_callsites[leaf_cs] += 1
                    if st.tx_first_stack_id < 0:
                        st.tx_first_stack_id = stack_id
                if op in ("INSERT", "UPDATE", "DELETE"):
                    st.is_write_tx = True
                    st.tx_tables_written.update(written_with_triggers)
            elif op in ("INSERT", "UPDATE", "DELETE"):
                # Autocommit DML commits immediately in SQLite -> bump db_commit_seq & log trigger-modified tables!
                self.db_commit_seq[db_id] += 1
                cver = self.db_commit_seq[db_id]
                clog = self.db_commit_log[db_id]
                clog.append((cver, cid, frozenset(written_with_triggers)))
                if len(clog) > 500:
                    del clog[:250]

            # 1. SQL Corpus (store FULL untruncated raw_sql_sample + actual observed params!)
            has_exact_params = via in ("base_repo", "direct_conn") and not is_many
            entry = self.sql_corpus.get(sql_norm)
            if entry is None:
                entry = {
                    "op": op,
                    "raw_sql_sample": sql,
                    "sample_params": _clone_sample_params(params) if has_exact_params else None,
                    "sample_via": via,
                    "count": 0,
                    "prod_count": 0,
                    "via_counts": Counter(),
                    "callsites": Counter(),
                    "stack_ids": Counter(),
                    "in_tx_count": 0,
                    "tables_read": read_tables,
                    "tables_written": written_tables,
                }
                self.sql_corpus[sql_norm] = entry
            elif entry["sample_params"] is None and has_exact_params and params is not None:
                entry["raw_sql_sample"] = sql
                entry["sample_params"] = _clone_sample_params(params)
                entry["sample_via"] = via
            entry["count"] += 1
            if has_prod_frame:
                entry["prod_count"] += 1
            entry["via_counts"][via] += 1
            if in_tx:
                entry["in_tx_count"] += 1
            if leaf_cs:
                entry["callsites"][leaf_cs] += 1
                if stack_id >= 0:
                    entry["stack_ids"][stack_id] += 1

            # Track bulk executemany DML separately (1 bulk execution, NEVER N row-by-row N+1 alerts!)
            if is_many and has_prod_frame and op in ("INSERT", "UPDATE", "DELETE"):
                bk = (leaf_cs, sql_norm)
                brec = self.bulk_executemany_agg.get(bk)
                if brec is None:
                    brec = {
                        "callsite": leaf_cs,
                        "op": op,
                        "via": via,
                        "sql_norm": sql_norm[:500],
                        "bulk_call_count": 0,
                        "total_rows_batched": 0,
                        "max_rows_in_call": 0,
                        "full_stack_id": stack_id,
                    }
                    self.bulk_executemany_agg[bk] = brec
                brec["bulk_call_count"] += 1
                rc_many = int(many_count or 0)
                brec["total_rows_batched"] += rc_many
                if rc_many > brec["max_rows_in_call"]:
                    brec["max_rows_in_call"] = rc_many

            # Determine analysis scope (ONLY real HTTP req# OR single physical tx_id!)
            scope_key: Optional[str] = None
            is_http_scope = False
            if req_id is not None:
                scope_key = op_scope_id
                is_http_scope = True
            elif active_tx_id is not None:
                scope_key = f"{test_id}::tx#{cid}:{active_tx_id}"
                is_http_scope = False

            # Update active scope for (a) Same-Request Cross-Callsite Dup SQL, (b) N+1, (c) Cross-Snapshot Tear
            if scope_key is not None and op in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                sc = self.active_scopes.get(scope_key)
                if sc is None:
                    rm = self.req_meta.get(req_id, {}) if req_id is not None else {}
                    sc = _ScopeTracker(
                        scope_key=scope_key,
                        is_http_req=is_http_scope,
                        req_id=req_id,
                        test_id=test_id,
                        http_method=rm.get("method", ""),
                        http_path=rm.get("path", ""),
                        http_endpoint=rm.get("endpoint", ""),
                    )
                    sc._write_seqs = []
                    self.active_scopes[scope_key] = sc

                sc.event_seq += 1
                ev_seq = sc.event_seq

                # Track writes in scope (including trigger-modified target tables like source_revision triggers!)
                if op in ("INSERT", "UPDATE", "DELETE"):
                    sc.has_any_write = True
                    sc.last_write_seq = ev_seq
                    sc._write_seqs.append(ev_seq)
                    for tbl in written_with_triggers:
                        sc.table_write_seq[tbl] = ev_seq

                # Track product-frame queries in scope
                if has_prod_frame:
                    # (a) N+1 varying params (ONLY single-row statements; executemany is already bulked!)
                    if not is_many:
                        n1k = (leaf_cs, sql_norm)
                        ng = sc.n1_groups.get(n1k)
                        if ng is None:
                            ng = {
                                "count": 0,
                                "params_sigs": set(),
                                "op": op,
                                "via": via,
                                "raw_sql_sample": sql[:600],
                                "stack_id": stack_id,
                                "stack_ids": [],
                            }
                            sc.n1_groups[n1k] = ng
                        ng["count"] += 1
                        if stack_id >= 0 and stack_id not in ng["stack_ids"] and len(ng["stack_ids"]) < 50:
                            ng["stack_ids"].append(stack_id)
                        if len(ng["params_sigs"]) < 500:
                            ng["params_sigs"].add(params_sig)

                    # (b) Same-request / same-tx duplicate SQL using EXACT SQL + FULL typed params + DB + snapshot ownership!
                    if op == "SELECT":
                        dk = (db_id, cid, exact_sql_sig, params_sig)
                        cur_wseq_snap = {t: sc.table_write_seq.get(t, 0) for t in read_tables}
                        cur_db_cver = self.db_commit_seq.get(db_id, 0)
                        is_cmd_replay = any(
                            "core/services/workbench/commands.py:" in fr for fr in full_stack
                        )
                        prev = sc.seen_selects.get(dk)
                        if prev is None:
                            sc.seen_selects[dk] = {
                                "callsites": [leaf_cs],
                                "stack_ids": [stack_id],
                                "read_tables": tuple(read_tables),
                                "write_seq": cur_wseq_snap,
                                "any_write_seq": sc.last_write_seq,
                                "db_commit_ver": cur_db_cver,
                                "lock_seq": sc.lock_upgrade_seq,
                                "tx_id": active_tx_id,
                                "raw_sql_sample": sql,
                                "is_cmd_replay": is_cmd_replay,
                            }
                        else:
                            had_intervening_write = any(
                                sc.table_write_seq.get(t, 0) > prev["write_seq"].get(t, 0)
                                for t in read_tables
                            )
                            had_intervening_db_commit = (cur_db_cver > prev["db_commit_ver"])
                            had_any_scope_write = (sc.last_write_seq > prev["any_write_seq"])
                            had_lock_upgrade = (
                                sc.lock_upgrade_seq > prev["lock_seq"]
                                or (is_cmd_replay and prev["is_cmd_replay"] and active_tx_id != prev["tx_id"])
                            )
                            # In autocommit (active_tx_id is None), each SELECT opens a fresh snapshot!
                            # An intervening commit or write invalidates redundant-dup proof -> demote to autocommit_reread_cues!
                            same_explicit_snapshot = (active_tx_id is not None and active_tx_id == prev["tx_id"])
                            both_autocommit = (active_tx_id is None and prev["tx_id"] is None)
                            if leaf_cs not in prev["callsites"]:
                                prev["callsites"].append(leaf_cs)
                                prev["stack_ids"].append(stack_id)
                            cs_tuple = tuple(sorted(prev["callsites"]))
                            is_cross = len(cs_tuple) >= 2

                            if had_intervening_write or had_lock_upgrade:
                                self.dup_legit_raw_events += 1
                                reason = (
                                    "lock_upgrade_recheck"
                                    if had_lock_upgrade and not had_intervening_write
                                    else ("intervening_write_and_lock" if had_lock_upgrade else "intervening_write")
                                )
                                ak = (exact_sql_sig, cs_tuple, reason)
                                rec = self.dup_legit_agg.get(ak)
                                if rec is None:
                                    rec = {
                                        "kind": "legit_recheck_after_write_or_lock",
                                        "reason": reason,
                                        "is_cross_callsite": is_cross,
                                        "callsites": list(cs_tuple),
                                        "stack_ids": list(prev["stack_ids"][:6]),
                                        "exact_sql_hash": exact_sql_sig,
                                        "sql_norm": sql_norm[:500],
                                        "raw_sql_sample": prev["raw_sql_sample"][:2000],
                                        "tables_read": list(read_tables),
                                        "dup_event_count": 0,
                                        "sample_scopes": [],
                                    }
                                    self.dup_legit_agg[ak] = rec
                                rec["dup_event_count"] += 1
                                if len(rec["sample_scopes"]) < 5:
                                    sc_desc = f"{sc.http_method} {sc.http_path} ({scope_key})" if is_http_scope else scope_key
                                    if sc_desc not in rec["sample_scopes"]:
                                        rec["sample_scopes"].append(sc_desc)
                            elif both_autocommit and (had_intervening_db_commit or had_any_scope_write):
                                # Autocommit reads across an intervening DB commit/write (e.g., version 1 -> 2 or trigger table)
                                # MUST NOT be classified as confirmed redundant dup!
                                self.dup_autocommit_reread_raw_events += 1
                                ak = (exact_sql_sig, cs_tuple)
                                rec = self.dup_autocommit_reread_cues.get(ak)
                                if rec is None:
                                    rec = {
                                        "kind": "autocommit_reread_cue",
                                        "reason": "autocommit_intervening_commit_or_write",
                                        "is_cross_callsite": is_cross,
                                        "callsites": list(cs_tuple),
                                        "stack_ids": list(prev["stack_ids"][:6]),
                                        "exact_sql_hash": exact_sql_sig,
                                        "sql_norm": sql_norm[:500],
                                        "raw_sql_sample": prev["raw_sql_sample"][:2000],
                                        "tables_read": list(read_tables),
                                        "dup_event_count": 0,
                                        "sample_scopes": [],
                                    }
                                    self.dup_autocommit_reread_cues[ak] = rec
                                rec["dup_event_count"] += 1
                                if len(rec["sample_scopes"]) < 5:
                                    sc_desc = f"{sc.http_method} {sc.http_path} ({scope_key})" if is_http_scope else scope_key
                                    if sc_desc not in rec["sample_scopes"]:
                                        rec["sample_scopes"].append(sc_desc)
                            elif (same_explicit_snapshot or (both_autocommit and not had_intervening_db_commit and not had_any_scope_write)):
                                self.dup_true_raw_events += 1
                                ak = (exact_sql_sig, cs_tuple)
                                rec = self.dup_true_agg.get(ak)
                                if rec is None:
                                    rec = {
                                        "kind": "true_same_request_dup",
                                        "is_cross_callsite": is_cross,
                                        "callsites": list(cs_tuple),
                                        "stack_ids": list(prev["stack_ids"][:6]),
                                        "exact_sql_hash": exact_sql_sig,
                                        "sql_norm": sql_norm[:500],
                                        "raw_sql_sample": prev["raw_sql_sample"][:2000],
                                        "tables_read": list(read_tables),
                                        "dup_event_count": 0,
                                        "http_event_count": 0,
                                        "tx_event_count": 0,
                                        "sample_scopes": [],
                                    }
                                    self.dup_true_agg[ak] = rec
                                rec["dup_event_count"] += 1
                                if is_http_scope:
                                    rec["http_event_count"] += 1
                                else:
                                    rec["tx_event_count"] += 1
                                if len(rec["sample_scopes"]) < 5:
                                    sc_desc = f"{sc.http_method} {sc.http_path} ({scope_key})" if is_http_scope else scope_key
                                    if sc_desc not in rec["sample_scopes"]:
                                        rec["sample_scopes"].append(sc_desc)

                            # Update baseline for subsequent repeats in same scope
                            prev["write_seq"] = cur_wseq_snap
                            prev["any_write_seq"] = sc.last_write_seq
                            prev["db_commit_ver"] = cur_db_cver
                            prev["lock_seq"] = sc.lock_upgrade_seq
                            prev["tx_id"] = active_tx_id

                        # (c) Cross-snapshot tear event log (HTTP requests only)
                        if is_http_scope:
                            if active_tx_id is not None:
                                boundary = f"tx#{cid}:{active_tx_id}"
                                is_exp = True
                            else:
                                self._autocommit_seq += 1
                                boundary = f"autocommit#{self._autocommit_seq}"
                                is_exp = False
                            cur_db_cver = self.db_commit_seq.get(db_id, 0)
                            sc.read_events.append(
                                (ev_seq, boundary, is_exp, tuple(read_tables), leaf_cs, stack_id, sql_norm[:200], db_id, cid, cur_db_cver)
                            )

            # 3. Same-tx write-then-reread (schema-bound PK/UNIQUE proof vs non-PK group column cues!)
            if has_prod_frame and active_tx_id is not None:
                if op in ("INSERT", "UPDATE"):
                    for tbl in written_tables:
                        st.write_log.append({
                            "table": tbl,
                            "write_op": op,
                            "write_cs": leaf_cs,
                            "write_stack_id": stack_id,
                            "write_sql_norm": sql_norm[:400],
                            "col_keys": col_keys,
                        })
                elif op == "SELECT" and in_tx_before and st.write_log:
                    _ensure_schema_metadata()
                    for tbl in read_tables:
                        tbl_key_sets = _SCHEMA_KEY_SETS.get(tbl, [])
                        matched_w = None
                        matched_pk_label = ""
                        matched_group_col = ""
                        matched_reread_kind = "exact_pk_reread"
                        matched_entity_kind: Optional[str] = None
                        key_overlap: Set[str] = set()
                        derived_id_col = _DERIVED_IDENTITY_KEY_COL.get(tbl)
                        for wrec in reversed(st.write_log):
                            if wrec["table"] == tbl:
                                w_ck = wrec["col_keys"]
                                if w_ck and col_keys:
                                    overlaps_by_col: Dict[str, Set[str]] = {}
                                    for cname in (set(w_ck.keys()) & set(col_keys.keys())):
                                        ov = w_ck[cname] & col_keys[cname]
                                        if ov:
                                            overlaps_by_col[cname] = ov
                                    if overlaps_by_col:
                                        # Check if ALL columns of any schema PK or UNIQUE index are matched!
                                        pk_hit_set: Optional[FrozenSet[str]] = None
                                        for ks in tbl_key_sets:
                                            if ks and ks.issubset(overlaps_by_col.keys()):
                                                pk_hit_set = ks
                                                break
                                        if pk_hit_set is not None:
                                            matched_w = wrec
                                            matched_pk_label = "+".join(sorted(pk_hit_set))
                                            matched_reread_kind = "exact_pk_reread"
                                            matched_entity_kind = None
                                            key_overlap = set().union(*(overlaps_by_col[c] for c in pk_hit_set))
                                            break
                                        elif not matched_group_col:
                                            # Non-PK FK/group column match -> record as group_col_reread_cues
                                            first_gc = sorted(overlaps_by_col.keys())[0]
                                            matched_w = wrec
                                            matched_group_col = first_gc
                                            key_overlap = overlaps_by_col[first_gc]
                                if matched_w is None:
                                    matched_w = wrec
                            elif (
                                derived_id_col is not None
                                and col_keys
                                and derived_id_col in col_keys
                                and wrec["col_keys"]
                            ):
                                trigger_kinds = [
                                    exp_kind
                                    for tgt_tbl, exp_kind in _SCHEMA_TRIGGER_TARGET_KINDS.get(
                                        (wrec["table"], wrec["write_op"]), ()
                                    )
                                    if tgt_tbl == tbl
                                ]
                                if not trigger_kinds:
                                    continue
                                if None in trigger_kinds:
                                    cand_entity_kind: Optional[str] = None
                                else:
                                    r_kind_vals = col_keys.get("kind")
                                    if not r_kind_vals:
                                        continue
                                    matching_kinds = [
                                        exp_kind
                                        for exp_kind in trigger_kinds
                                        if f"s:{exp_kind}" in r_kind_vals
                                    ]
                                    if not matching_kinds:
                                        continue
                                    cand_entity_kind = matching_kinds[0]
                                r_raw_vals = {
                                    v.split(":", 1)[1] for v in col_keys[derived_id_col] if ":" in v
                                }
                                if r_raw_vals:
                                    w_tbl_key_sets = _SCHEMA_KEY_SETS.get(wrec["table"], [])
                                    found_derived = False
                                    for wks in w_tbl_key_sets:
                                        if len(wks) != 1:
                                            continue
                                        w_pk_col = next(iter(wks))
                                        w_vals = wrec["col_keys"].get(w_pk_col)
                                        if not w_vals:
                                            continue
                                        w_raw_vals = {v.split(":", 1)[1] for v in w_vals if ":" in v}
                                        ov_raw = w_raw_vals & r_raw_vals
                                        if ov_raw:
                                            matched_w = wrec
                                            matched_pk_label = f"{wrec['table']}.{w_pk_col}->{tbl}.{derived_id_col}"
                                            matched_reread_kind = "trigger_or_derived_reread"
                                            matched_entity_kind = cand_entity_kind
                                            key_overlap = {f"k:{val}" for val in ov_raw}
                                            found_derived = True
                                            break
                                    if found_derived:
                                        break
                        if matched_w is not None:
                            w_file, w_line = _split_callsite(matched_w["write_cs"])
                            r_file, r_line = _split_callsite(leaf_cs)
                            if matched_pk_label and key_overlap:
                                rk_km = (
                                    matched_w["table"],
                                    tbl,
                                    w_file,
                                    w_line,
                                    r_file,
                                    r_line,
                                    matched_pk_label,
                                    matched_entity_kind or "",
                                )
                                rec = self.tx_wr_key_matched.get(rk_km)
                                if rec is None:
                                    rec = {
                                        "table": tbl,
                                        "write_table": matched_w["table"],
                                        "match_tier": matched_reread_kind,
                                        "reread_kind": matched_reread_kind,
                                        "matched_pk_col": matched_pk_label,
                                        "matched_entity_kind": matched_entity_kind,
                                        "sample_matched_keys": sorted(key_overlap)[:6],
                                        "write_op": matched_w["write_op"],
                                        "write_file": w_file,
                                        "write_line": w_line,
                                        "write_callsite": matched_w["write_cs"],
                                        "write_stack_id": matched_w["write_stack_id"],
                                        "write_sql_norm": matched_w["write_sql_norm"],
                                        "read_file": r_file,
                                        "read_line": r_line,
                                        "read_callsite": leaf_cs,
                                        "read_stack_id": stack_id,
                                        "read_sql_norm": sql_norm[:400],
                                        "raw_read_sql_sample": sql[:600],
                                        "count": 0,
                                        "tests": set(),
                                    }
                                    self.tx_wr_key_matched[rk_km] = rec
                                rec["count"] += 1
                                if len(rec["tests"]) < 10:
                                    rec["tests"].add(test_id)
                            elif matched_group_col and key_overlap:
                                rk_gc = (tbl, w_file, w_line, r_file, r_line, matched_group_col)
                                rec = self.tx_wr_group_col_cues.get(rk_gc)
                                if rec is None:
                                    rec = {
                                        "table": tbl,
                                        "match_tier": "group_col_reread_cue",
                                        "matched_group_col": matched_group_col,
                                        "sample_matched_keys": sorted(key_overlap)[:6],
                                        "write_op": matched_w["write_op"],
                                        "write_file": w_file,
                                        "write_line": w_line,
                                        "write_callsite": matched_w["write_cs"],
                                        "write_stack_id": matched_w["write_stack_id"],
                                        "write_sql_norm": matched_w["write_sql_norm"],
                                        "read_file": r_file,
                                        "read_line": r_line,
                                        "read_callsite": leaf_cs,
                                        "read_stack_id": stack_id,
                                        "read_sql_norm": sql_norm[:400],
                                        "raw_read_sql_sample": sql[:600],
                                        "count": 0,
                                        "tests": set(),
                                    }
                                    self.tx_wr_group_col_cues[rk_gc] = rec
                                rec["count"] += 1
                                if len(rec["tests"]) < 10:
                                    rec["tests"].add(test_id)
                            else:
                                rk_tbl = (tbl, w_file, w_line, r_file, r_line)
                                rec = self.tx_wr_table_only.get(rk_tbl)
                                if rec is None:
                                    rec = {
                                        "table": tbl,
                                        "match_tier": "table_level_same_tx",
                                        "matched_pk_col": "",
                                        "sample_matched_keys": [],
                                        "write_op": matched_w["write_op"],
                                        "write_file": w_file,
                                        "write_line": w_line,
                                        "write_callsite": matched_w["write_cs"],
                                        "write_stack_id": matched_w["write_stack_id"],
                                        "write_sql_norm": matched_w["write_sql_norm"],
                                        "read_file": r_file,
                                        "read_line": r_line,
                                        "read_callsite": leaf_cs,
                                        "read_stack_id": stack_id,
                                        "read_sql_norm": sql_norm[:400],
                                        "raw_read_sql_sample": sql[:600],
                                        "count": 0,
                                        "tests": set(),
                                    }
                                    self.tx_wr_table_only[rk_tbl] = rec
                                rec["count"] += 1
                                if len(rec["tests"]) < 10:
                                    rec["tests"].add(test_id)

    def record_tx_io(self, op: str, path: Any, mode: str) -> None:
        if not self.active or self.in_io_hook():
            return
        if self.current_test == "<session>":
            return
        tx_info = self.active_tx_summary()
        if tx_info is None:
            return
        try:
            self.set_io_hook(True)
            immediate_prod, full_stack = _inspect_io_immediate_caller(skip_frames=3)
            if immediate_prod is None:
                return
            p_str = os.fspath(path) if hasattr(path, "__fspath__") else str(path)
            if isinstance(p_str, bytes):
                p_str = p_str.decode("utf-8", errors="replace")
            # Exclude coverage/pytest artifact files only, NEVER /tmp/ or /var/folders/!
            if ".coverage" in p_str or "v5_unified_dynamic" in p_str:
                return
            key = (op, mode, immediate_prod)
            with self.lock:
                stack_id = self.intern_stack(full_stack)
                rec = self.tx_file_io.get(key)
                if rec is None:
                    rec = {
                        "op": op,
                        "mode": mode,
                        "callsite": immediate_prod,
                        "stack_id": stack_id,
                        "sample_path": p_str[:240],
                        "tx_info_sample": tx_info,
                        "count": 0,
                        "tests": set(),
                    }
                    self.tx_file_io[key] = rec
                rec["count"] += 1
                if len(rec["tests"]) < 10:
                    rec["tests"].add(self.current_test)
        finally:
            self.set_io_hook(False)

    # -----------------------------------------------------------------
    # AST __code__ Targeted Value Probe Recorders
    # -----------------------------------------------------------------
    def probe_param(self, site_id: str, val: Any) -> None:
        if not self.active:
            return
        caller_kind, caller_loc = _classify_caller_frame(skip_frames=3)
        val_kind = _classify_runtime_value(val)
        test_id = self.current_test
        is_mock = val_kind.startswith(("mock:", "test_class:"))
        with self.lock:
            st = self.ast_probe_param_stats.get(site_id)
            if st is None:
                st = {
                    "total_calls": 0,
                    "by_val_kind": Counter(),
                    "none_by_caller_kind": Counter(),
                    "none_caller_locs": Counter(),
                    "non_none_by_caller_kind": Counter(),
                    "non_none_caller_locs": Counter(),
                    "mock_or_test_class_callers": Counter(),
                    "sample_tests_with_none": [],
                }
                self.ast_probe_param_stats[site_id] = st
            st["total_calls"] += 1
            st["by_val_kind"][val_kind] += 1
            if val is None:
                st["none_by_caller_kind"][caller_kind] += 1
                if len(st["none_caller_locs"]) < 30 or caller_loc in st["none_caller_locs"]:
                    st["none_caller_locs"][caller_loc] += 1
                if len(st["sample_tests_with_none"]) < 8 and test_id not in st["sample_tests_with_none"]:
                    st["sample_tests_with_none"].append(test_id)
            else:
                st["non_none_by_caller_kind"][caller_kind] += 1
                if len(st["non_none_caller_locs"]) < 20 or caller_loc in st["non_none_caller_locs"]:
                    st["non_none_caller_locs"][caller_loc] += 1
            if is_mock:
                if len(st["mock_or_test_class_callers"]) < 20 or caller_loc in st["mock_or_test_class_callers"]:
                    st["mock_or_test_class_callers"][f"{caller_kind}:{caller_loc} -> {val_kind}"] += 1
                if test_id != "<session>":
                    trec = self._ensure_test_record(test_id)
                    trec["passed_mock_arg_count"] += 1

    def probe_guard_branch(self, site_id: str, branch_taken: bool) -> None:
        """Record taken if/else branch WITHOUT ever re-evaluating bool(cond) on the test expression."""
        if not self.active:
            return
        caller_kind, caller_loc = _classify_caller_frame(skip_frames=3)
        test_id = self.current_test
        with self.lock:
            st = self.ast_probe_guard_stats.get(site_id)
            if st is None:
                st = {
                    "true_count": 0,
                    "false_count": 0,
                    "true_by_caller_kind": Counter(),
                    "false_by_caller_kind": Counter(),
                    "true_caller_locs": Counter(),
                    "false_caller_locs": Counter(),
                    "sample_true_tests": [],
                    "sample_false_tests": [],
                }
                self.ast_probe_guard_stats[site_id] = st
            if branch_taken:
                st["true_count"] += 1
                st["true_by_caller_kind"][caller_kind] += 1
                if len(st["true_caller_locs"]) < 20 or caller_loc in st["true_caller_locs"]:
                    st["true_caller_locs"][caller_loc] += 1
                if len(st["sample_true_tests"]) < 6 and test_id not in st["sample_true_tests"]:
                    st["sample_true_tests"].append(test_id)
            else:
                st["false_count"] += 1
                st["false_by_caller_kind"][caller_kind] += 1
                if len(st["false_caller_locs"]) < 20 or caller_loc in st["false_caller_locs"]:
                    st["false_caller_locs"][caller_loc] += 1
                if len(st["sample_false_tests"]) < 6 and test_id not in st["sample_false_tests"]:
                    st["sample_false_tests"].append(test_id)

    def probe_guard(self, site_id: str, cond_val: Any) -> bool:
        """Evaluate bool(cond_val) ONCE, record branch taken, and return pure bool so `if` never re-evaluates `__bool__`."""
        taken = bool(cond_val)
        if self.active:
            self.probe_guard_branch(site_id, taken)
        return taken

    def probe_ternary(self, site_id: str, branch_taken: bool, val: Any) -> Any:
        if not self.active:
            return val
        caller_kind, _ = _classify_caller_frame(skip_frames=3)
        with self.lock:
            st = self.ast_probe_ternary_stats.get(site_id)
            if st is None:
                st = {
                    "true_arm_count": 0,
                    "false_arm_count": 0,
                    "true_by_caller_kind": Counter(),
                    "false_by_caller_kind": Counter(),
                }
                self.ast_probe_ternary_stats[site_id] = st
            if branch_taken:
                st["true_arm_count"] += 1
                st["true_by_caller_kind"][caller_kind] += 1
            else:
                st["false_arm_count"] += 1
                st["false_by_caller_kind"][caller_kind] += 1
        return val

    def probe_except(self, site_id: str) -> None:
        if not self.active:
            return
        exc_type = sys.exc_info()[0]
        exc_name = (
            f"{exc_type.__module__}.{exc_type.__qualname__}"
            if exc_type is not None
            else "<none>"
        )
        caller_kind, _ = _classify_caller_frame(skip_frames=3)
        test_id = self.current_test
        with self.lock:
            st = self.ast_probe_except_stats.get(site_id)
            if st is None:
                st = {
                    "total_caught": 0,
                    "exc_types": Counter(),
                    "by_caller_kind": Counter(),
                    "sample_tests": [],
                }
                self.ast_probe_except_stats[site_id] = st
            st["total_caught"] += 1
            st["exc_types"][exc_name] += 1
            st["by_caller_kind"][caller_kind] += 1
            if len(st["sample_tests"]) < 8 and test_id not in st["sample_tests"]:
                st["sample_tests"].append(test_id)


_STATE = _V5LedgerState()

# Globals for monkeypatches & cleanup
_ORIG_SQLITE_CONNECT = sqlite3.connect
_ORIG_OPEN = builtins.open
_ORIG_OS_REPLACE = os.replace
_ORIG_OS_REMOVE = os.remove
_ORIG_OS_UNLINK = os.unlink
_ORIG_OS_OPEN = os.open
_ORIG_OS_FSYNC = os.fsync
_ORIG_BASE_EXECUTE = None
_ORIG_BASE_EXECUTEMANY = None
_ORIG_CONFIGURE_CONN = None
_ORIG_REQUEST_FRAME_INIT = None
_ORIG_REQUEST_FRAME_FINISH = None
_CURRENT_LIFECYCLE_FRAME_FN = None
_FLASK_SIGNALS_CONNECTED = False
_PATCHED = False
_AST_SWAPPED_ORIGINALS: List[Tuple[Any, types.CodeType]] = []


# =====================================================================
# AST __code__ Targeted Value Probe Engine (Zero sys.settrace Collision!)
# =====================================================================
AST_PROBE_TARGETS: List[Tuple[str, str]] = [
    # Mandatory targets from V5 roadmap / prompt
    ("core.services.workbench.dashboard.analysis", "read_dashboard_analysis"),
    ("core.models.workbench_resource_table_query", "normalize_column_filters"),
    ("core.models.workbench_resource_table_query", "table_columns"),
    ("core.models.workbench_resource_table_query", "toolbar_scope"),
    ("core.algorithm_runtime.busy_block_skip", "advance_busy_block"),
    ("core.infrastructure.maintenance_lock", "_apply_maintenance_lock_token"),
    ("core.infrastructure.maintenance_lock", "_pid_exists"),
    ("core.infrastructure.maintenance_lock", "is_maintenance_window_active"),
    ("core.services.workbench.history.metrics", "_run"),
    ("core.services.workbench.history.metrics", "_trial"),
    ("core.services.workbench.history.metrics", "_scope"),
    ("core.services.workbench.history.metrics", "_quantity"),
    ("core.services.workbench.history.metrics", "project_history_metrics"),
    ("core.services.workbench.history.reading", "HistoryReader.decision"),
    ("core.services.workbench.history.reading", "_cached"),
    ("core.services.workbench.history.reading", "_translate_missing_source"),
    # Inline-ternary & V4 branch_context candidates
    ("core.services.workbench.run.preflight_facts", "PreflightFacts.calendar"),
    ("core.services.workbench.batch.projection", "BatchProjection.summary"),
    ("web.bootstrap.launcher_paths", "runtime_log_mirror_dir"),
    ("web.bootstrap.launcher_runtime_lock", "acquire_runtime_lock"),
    ("core.services.workbench.history.projection", "_shared_window"),
    ("core.services.workbench.history.queries", "_read"),
    ("core.services.workbench.history.queries", "read_decision_history"),
    ("core.models.workbench_execution_input", "normalize_report_input"),
    ("core.models.workbench_execution_input", "validate_actual_values"),
    ("core.models.workbench_outsourcing_input", "normalize_input"),
    ("core.models.workbench_outsourcing_input", "prepare_values"),
    ("core.services.workbench.facts.table_columns", "index_columns"),
    ("core.shared.strict_parse", "parse_required_int"),
    ("core.services.workbench.execution.field_workspace", "FieldWorkspaceService.file_cohort"),
    ("core.services.workbench.facts.resource_projection", "_ResourceMeasurement.values"),
    ("core.services.workbench.plan.occupancy", "read_execution_seed_segments"),
    ("core.services.workbench.run.candidate_adoption_constraints", "prepare_schedule_validation_context"),
    ("data.repositories.schedule_plan_query_repo", "SchedulePlanQueryRepository.list_schedule_rows"),
]


def _resolve_target_fn(mod_name: str, qualname: str) -> Tuple[Optional[types.FunctionType], Optional[str]]:
    try:
        mod = importlib.import_module(mod_name)
    except Exception as exc:
        return None, f"import_failed:{exc}"
    parts = qualname.split(".")
    obj: Any = mod
    for i, part in enumerate(parts):
        if i == len(parts) - 1 and isinstance(obj, type):
            raw = obj.__dict__.get(part)
            if isinstance(raw, (staticmethod, classmethod)):
                obj = raw.__func__
            elif isinstance(raw, property):
                obj = raw.fget
            else:
                obj = raw
        else:
            obj = getattr(obj, part, None)
        if obj is None:
            return None, f"attr_not_found:{qualname}"
    if not isinstance(obj, types.FunctionType):
        return None, f"not_function:{type(obj).__name__}"
    return obj, None


def _find_func_ast_node(tree: ast.Module, qualname: str, target_firstlineno: int) -> Optional[ast.FunctionDef]:
    parts = qualname.split(".")

    def _walk(body: List[ast.stmt], depth: int) -> Optional[ast.FunctionDef]:
        name = parts[depth]
        for node in body:
            if depth == len(parts) - 1:
                if isinstance(node, ast.FunctionDef) and node.name == name:
                    if node.lineno == target_firstlineno or abs(node.lineno - target_firstlineno) <= 3:
                        return node
            else:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == name:
                    found = _walk(node.body, depth + 1)
                    if found is not None:
                        return found
        return None

    return _walk(tree.body, 0)


def _expr_is_interesting_guard(test: ast.expr) -> bool:
    for n in ast.walk(test):
        if isinstance(n, ast.Compare):
            for op in n.ops:
                if isinstance(op, (ast.Is, ast.IsNot)):
                    return True
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            if n.func.id in ("isinstance", "hasattr", "callable"):
                return True
    return False


def _expr_brief(node: ast.expr) -> str:
    try:
        if hasattr(ast, "unparse"):
            return ast.unparse(node)[:120]
    except Exception:
        pass
    return ast.dump(node)[:120]


class _V5FnProbeTransformer(ast.NodeTransformer):
    """Instrument guards, ternaries, and except handlers in ONE target FunctionDef without changing line numbers."""

    def __init__(self, target_key: str, rel_file: str, func_node: ast.FunctionDef) -> None:
        self.target_key = target_key
        self.rel_file = rel_file
        self.func_node = func_node
        self.sites: List[Dict[str, Any]] = []
        self._seq = 0
        self._in_nested = False

    def _new_site(self, kind: str, lineno: int, detail: str) -> str:
        self._seq += 1
        sid = f"{self.target_key}#{kind}@{lineno}#{self._seq}"
        self.sites.append({
            "site_id": sid,
            "target": self.target_key,
            "file": self.rel_file,
            "line": lineno,
            "kind": kind,
            "detail": detail,
        })
        return sid

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        if node is not self.func_node:
            # Do not rewrite nested defs (keeps closure/freevars untouched!)
            return node
        # Strip decorators & annotations (evaluated at def-time, not inside __code__)
        node.decorator_list = []
        node.returns = None
        for arg in (
            getattr(node.args, "posonlyargs", [])
            + node.args.args
            + node.args.kwonlyargs
            + ([node.args.vararg] if node.args.vararg else [])
            + ([node.args.kwarg] if node.args.kwarg else [])
        ):
            arg.annotation = None
        # Also replace defaults with None placeholders (defaults live on fn.__defaults__, NOT inside fn.__code__!)
        node.args.defaults = [ast.Constant(value=None) for _ in node.args.defaults]
        node.args.kw_defaults = [
            (ast.Constant(value=None) if d is not None else None) for d in node.args.kw_defaults
        ]

        # Transform body
        new_body = [self.visit(stmt) for stmt in node.body]

        # Identify parameters to probe at function entry:
        # every param with a None default OR referenced in `is None`/`is not None`/`isinstance`
        all_params: List[str] = []
        for a in getattr(node.args, "posonlyargs", []) + node.args.args + node.args.kwonlyargs:
            if a.arg not in ("self", "cls"):
                all_params.append(a.arg)

        # Find params mentioned in guards or having defaults
        guard_names: Set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Compare) and any(isinstance(op, (ast.Is, ast.IsNot)) for op in sub.ops):
                for n in ast.walk(sub):
                    if isinstance(n, ast.Name):
                        guard_names.add(n.id)
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "isinstance":
                for n in ast.walk(sub):
                    if isinstance(n, ast.Name):
                        guard_names.add(n.id)

        # Also probe params with defaults (from original func_node before we knew)
        probe_params = [p for p in all_params if p in guard_names]
        # Cap at 6 params per function (always include nullable/guard-checked params)
        if not probe_params and all_params:
            probe_params = all_params[:3]

        entry_stmts: List[ast.stmt] = []
        for pname in probe_params:
            sid = self._new_site("param", node.lineno, f"param:{pname}")
            call = ast.Expr(
                value=ast.Call(
                    func=ast.Name(id="__v5_probe_param", ctx=ast.Load()),
                    args=[
                        ast.Constant(value=sid),
                        ast.Name(id=pname, ctx=ast.Load()),
                    ],
                    keywords=[],
                )
            )
            ast.copy_location(call, new_body[0] if new_body else node)
            ast.fix_missing_locations(call)
            entry_stmts.append(call)

        # Preserve docstring as first statement if present
        if (
            new_body
            and isinstance(new_body[0], ast.Expr)
            and isinstance(new_body[0].value, ast.Constant)
            and isinstance(new_body[0].value.value, str)
        ):
            node.body = [new_body[0]] + entry_stmts + new_body[1:]
        else:
            node.body = entry_stmts + new_body
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        return node

    def visit_If(self, node: ast.If) -> ast.AST:
        self.generic_visit(node)
        if _expr_is_interesting_guard(node.test):
            sid = self._new_site("guard", node.lineno, _expr_brief(node.test))
            # Wrap node.test with __v5_probe_guard(sid, test) which evaluates bool(val) ONCE
            # and returns a pure Python bool — NEVER injects a synthetic `else` block on line N,
            # so coverage.py records ZERO bogus self-loop arcs (e.g., 22->22)!
            probe_call = ast.Call(
                func=ast.Name(id="__v5_probe_guard", ctx=ast.Load()),
                args=[ast.Constant(value=sid), node.test],
                keywords=[],
            )
            ast.copy_location(probe_call, node.test)
            ast.fix_missing_locations(probe_call)
            node.test = probe_call
        return node

    def visit_IfExp(self, node: ast.IfExp) -> ast.AST:
        self.generic_visit(node)
        sid = self._new_site("ternary", node.lineno, _expr_brief(node.test))
        true_call = ast.Call(
            func=ast.Name(id="__v5_probe_ternary", ctx=ast.Load()),
            args=[ast.Constant(value=sid), ast.Constant(value=True), node.body],
            keywords=[],
        )
        false_call = ast.Call(
            func=ast.Name(id="__v5_probe_ternary", ctx=ast.Load()),
            args=[ast.Constant(value=sid), ast.Constant(value=False), node.orelse],
            keywords=[],
        )
        ast.copy_location(true_call, node.body)
        ast.copy_location(false_call, node.orelse)
        ast.fix_missing_locations(true_call)
        ast.fix_missing_locations(false_call)
        node.body = true_call
        node.orelse = false_call
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        self.generic_visit(node)
        exc_label = _expr_brief(node.type) if node.type is not None else "bare_except"
        sid = self._new_site("except", node.lineno, exc_label)
        call = ast.Expr(
            value=ast.Call(
                func=ast.Name(id="__v5_probe_except", ctx=ast.Load()),
                args=[ast.Constant(value=sid)],
                keywords=[],
            )
        )
        ast.copy_location(call, node.body[0] if node.body else node)
        ast.fix_missing_locations(call)
        node.body = [call] + node.body
        return node


def _install_ast_code_probes() -> None:
    # Expose probe hooks in builtins so swapped __code__ resolves via LOAD_GLOBAL safely
    builtins.__v5_probe_param = _STATE.probe_param  # type: ignore[attr-defined]
    builtins.__v5_probe_guard = _STATE.probe_guard  # type: ignore[attr-defined]
    builtins.__v5_probe_guard_branch = _STATE.probe_guard_branch  # type: ignore[attr-defined]
    builtins.__v5_probe_ternary = _STATE.probe_ternary  # type: ignore[attr-defined]
    builtins.__v5_probe_except = _STATE.probe_except  # type: ignore[attr-defined]

    file_ast_cache: Dict[str, Tuple[ast.Module, str]] = {}

    for mod_name, qualname in AST_PROBE_TARGETS:
        target_key = f"{mod_name}:{qualname}"
        fn, err = _resolve_target_fn(mod_name, qualname)
        if err is not None or fn is None:
            _STATE.ast_probe_setup_log.append({
                "target": target_key,
                "install_status": "failed",
                "status": "failed",
                "reason": err,
            })
            continue

        orig_code = fn.__code__
        if fn.__closure__ is not None or orig_code.co_freevars:
            _STATE.ast_probe_setup_log.append({
                "target": target_key,
                "install_status": "skipped_closure",
                "status": "skipped_closure",
                "reason": f"has_closure_or_freevars:{orig_code.co_freevars}",
            })
            continue

        src_file = orig_code.co_filename
        if not src_file or not os.path.isfile(src_file):
            _STATE.ast_probe_setup_log.append({
                "target": target_key,
                "install_status": "failed",
                "status": "failed",
                "reason": "no_source_file",
            })
            continue

        try:
            cached = file_ast_cache.get(src_file)
            if cached is None:
                with _ORIG_OPEN(src_file, "r", encoding="utf-8") as fh:
                    src_text = fh.read()
                parsed = ast.parse(src_text, filename=src_file)
                rel_file = _get_product_rel(src_file) or src_file
                file_ast_cache[src_file] = (parsed, rel_file)
            else:
                parsed, rel_file = cached

            fnode = _find_func_ast_node(parsed, qualname, orig_code.co_firstlineno)
            if fnode is None:
                _STATE.ast_probe_setup_log.append({
                    "target": target_key,
                    "install_status": "failed",
                    "status": "failed",
                    "reason": "ast_node_not_found",
                })
                continue

            cloned = copy.deepcopy(fnode)
            transformer = _V5FnProbeTransformer(target_key, rel_file, cloned)
            transformed = transformer.visit(cloned)
            if not transformer.sites:
                _STATE.ast_probe_setup_log.append({
                    "target": target_key,
                    "install_status": "failed",
                    "status": "failed",
                    "reason": "no_probe_sites",
                })
                continue

            wrapper_mod = ast.Module(body=[transformed], type_ignores=[])
            ast.fix_missing_locations(wrapper_mod)
            compiled_mod = compile(wrapper_mod, filename=src_file, mode="exec")

            new_code: Optional[types.CodeType] = None
            for const in compiled_mod.co_consts:
                if isinstance(const, types.CodeType) and const.co_name == orig_code.co_name:
                    new_code = const
                    break
            if new_code is None:
                _STATE.ast_probe_setup_log.append({
                    "target": target_key,
                    "install_status": "failed",
                    "status": "failed",
                    "reason": "compiled_code_not_found",
                })
                continue

            # Strict compatibility check before swapping __code__
            if (
                new_code.co_freevars
                or new_code.co_argcount != orig_code.co_argcount
                or new_code.co_kwonlyargcount != orig_code.co_kwonlyargcount
                or getattr(new_code, "co_posonlyargcount", 0) != getattr(orig_code, "co_posonlyargcount", 0)
            ):
                _STATE.ast_probe_setup_log.append({
                    "target": target_key,
                    "install_status": "skipped_closure" if new_code.co_freevars else "failed",
                    "status": "skipped_closure" if new_code.co_freevars else "failed",
                    "reason": "signature_or_freevar_mismatch",
                })
                continue

            fn.__code__ = new_code
            _AST_SWAPPED_ORIGINALS.append((fn, orig_code))
            for s in transformer.sites:
                _STATE.ast_probe_sites[s["site_id"]] = s
            _STATE.ast_probe_setup_log.append({
                "target": target_key,
                "install_status": "installed",
                "status": "installed",
                "file": rel_file,
                "line": orig_code.co_firstlineno,
                "sites_count": len(transformer.sites),
            })
        except Exception as exc:
            _STATE.ast_probe_setup_log.append({
                "target": target_key,
                "install_status": "failed",
                "status": "failed",
                "reason": f"exception:{type(exc).__name__}:{exc}",
            })


def _uninstall_ast_code_probes() -> None:
    for fn, orig_code in _AST_SWAPPED_ORIGINALS:
        try:
            fn.__code__ = orig_code
        except Exception:
            pass
    _AST_SWAPPED_ORIGINALS.clear()
    for name in (
        "__v5_probe_param",
        "__v5_probe_guard",
        "__v5_probe_guard_branch",
        "__v5_probe_ternary",
        "__v5_probe_except",
    ):
        if hasattr(builtins, name):
            delattr(builtins, name)


# =====================================================================
# SQLite, BaseRepository, Flask Signal, RequestFrame & File I/O Hooks
# =====================================================================
class _V5TrackedCursor(sqlite3.Cursor):
    def execute(self, sql, *args):
        conn = self.connection
        if (
            not _STATE.active
            or _STATE.in_base_repo_depth() > 0
            or getattr(conn, "_v5_direct_exec_depth", 0) > 0
            or getattr(conn, "_v5_executemany_depth", 0) > 0
        ):
            return super().execute(sql, *args)
        start_ts = time.perf_counter()
        try:
            in_tx_before = bool(conn.in_transaction)
        except Exception:
            in_tx_before = False
        conn._v5_direct_exec_depth = getattr(conn, "_v5_direct_exec_depth", 0) + 1
        try:
            res = super().execute(sql, *args)
        finally:
            conn._v5_direct_exec_depth = max(0, getattr(conn, "_v5_direct_exec_depth", 1) - 1)
        # Only reached if execute() SUCCEEDED (failed BEGIN IMMEDIATE never records a ghost tx!)
        try:
            in_tx_after = bool(conn.in_transaction)
        except Exception:
            in_tx_after = in_tx_before
        params = args[0] if args else None
        try:
            lrid = res.lastrowid
        except Exception:
            lrid = None
        _STATE.record_sql(
            conn,
            sql,
            params,
            "direct_conn",
            in_tx_before,
            in_tx_after,
            stmt_start_ts=start_ts,
            lastrowid=lrid,
        )
        return res

    def executemany(self, sql, seq_of_params):
        conn = self.connection
        if (
            not _STATE.active
            or _STATE.in_base_repo_depth() > 0
            or getattr(conn, "_v5_executemany_depth", 0) > 0
        ):
            return super().executemany(sql, seq_of_params)
        start_ts = time.perf_counter()
        seq_list = seq_of_params if isinstance(seq_of_params, (list, tuple)) else list(seq_of_params)
        try:
            in_tx_before = bool(conn.in_transaction)
        except Exception:
            in_tx_before = False
        conn._v5_executemany_depth = getattr(conn, "_v5_executemany_depth", 0) + 1
        try:
            res = super().executemany(sql, seq_list)
        finally:
            conn._v5_executemany_depth = max(0, getattr(conn, "_v5_executemany_depth", 1) - 1)
        try:
            in_tx_after = bool(conn.in_transaction)
        except Exception:
            in_tx_after = in_tx_before
        sample = seq_list[0] if seq_list else None
        _STATE.record_sql(
            conn,
            sql,
            sample,
            "direct_conn",
            in_tx_before,
            in_tx_after,
            is_many=True,
            many_count=len(seq_list),
            stmt_start_ts=start_ts,
        )
        return res


def _make_tracked_conn_class(base_cls):
    class _V5TrackedConnection(base_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._v5_user_trace_cb = None
            self._v5_executemany_depth = 0
            self._v5_direct_exec_depth = 0
            self._v5_db_id = None
            _STATE.register_conn(self)
            super().set_trace_callback(self._v5_composite_trace)

        def _v5_composite_trace(self, sql: str) -> None:
            user_cb = self._v5_user_trace_cb
            if user_cb is not None:
                user_cb(sql)
            # Suppress per-row trace callback during executemany, direct execute, or BaseRepository!
            if (
                _STATE.active
                and _STATE.in_base_repo_depth() == 0
                and self._v5_executemany_depth == 0
                and self._v5_direct_exec_depth == 0
            ):
                try:
                    in_tx = bool(self.in_transaction)
                except sqlite3.Error:
                    in_tx = False
                _STATE.record_sql(self, sql, None, "trace_fallback", in_tx, in_tx)

        def cursor(self, factory=_V5TrackedCursor):
            return super().cursor(factory)

        def execute(self, sql, *args):
            if (
                not _STATE.active
                or _STATE.in_base_repo_depth() > 0
                or self._v5_direct_exec_depth > 0
                or self._v5_executemany_depth > 0
            ):
                return super().execute(sql, *args)
            start_ts = time.perf_counter()
            try:
                in_tx_before = bool(self.in_transaction)
            except Exception:
                in_tx_before = False
            self._v5_direct_exec_depth += 1
            try:
                cur = super().execute(sql, *args)
            finally:
                self._v5_direct_exec_depth = max(0, self._v5_direct_exec_depth - 1)
            # Only reached after execute() succeeds (failed BEGIN IMMEDIATE never leaks a ghost write-tx!)
            try:
                in_tx_after = bool(self.in_transaction)
            except Exception:
                in_tx_after = in_tx_before
            params = args[0] if args else None
            try:
                lrid = cur.lastrowid
            except Exception:
                lrid = None
            _STATE.record_sql(
                self,
                sql,
                params,
                "direct_conn",
                in_tx_before,
                in_tx_after,
                stmt_start_ts=start_ts,
                lastrowid=lrid,
            )
            return cur

        def executemany(self, sql, seq_of_params):
            if (
                not _STATE.active
                or _STATE.in_base_repo_depth() > 0
                or self._v5_executemany_depth > 0
            ):
                return super().executemany(sql, seq_of_params)
            start_ts = time.perf_counter()
            seq_list = seq_of_params if isinstance(seq_of_params, (list, tuple)) else list(seq_of_params)
            try:
                in_tx_before = bool(self.in_transaction)
            except Exception:
                in_tx_before = False
            self._v5_executemany_depth += 1
            try:
                cur = super().executemany(sql, seq_list)
            finally:
                self._v5_executemany_depth = max(0, self._v5_executemany_depth - 1)
            try:
                in_tx_after = bool(self.in_transaction)
            except Exception:
                in_tx_after = in_tx_before
            sample = seq_list[0] if seq_list else None
            _STATE.record_sql(
                self,
                sql,
                sample,
                "direct_conn",
                in_tx_before,
                in_tx_after,
                is_many=True,
                many_count=len(seq_list),
                stmt_start_ts=start_ts,
            )
            return cur

        def set_trace_callback(self, trace_callback):
            self._v5_user_trace_cb = trace_callback
            super().set_trace_callback(self._v5_composite_trace)

        def commit(self):
            # Suppress pre-execution SQLite trace callback so a failing COMMIT (e.g. deferred FK IntegrityError)
            # NEVER prematurely finalizes the open transaction or bumps db_commit_seq!
            self._v5_direct_exec_depth += 1
            try:
                res = super().commit()
            finally:
                self._v5_direct_exec_depth = max(0, self._v5_direct_exec_depth - 1)
            try:
                still_in_tx = bool(self.in_transaction)
            except Exception:
                still_in_tx = False
            if not still_in_tx:
                _STATE.on_conn_commit_or_rollback(self, "COMMIT_METHOD")
            return res

        def rollback(self):
            self._v5_direct_exec_depth += 1
            try:
                res = super().rollback()
            finally:
                self._v5_direct_exec_depth = max(0, self._v5_direct_exec_depth - 1)
            try:
                still_in_tx = bool(self.in_transaction)
            except Exception:
                still_in_tx = False
            if not still_in_tx:
                _STATE.on_conn_commit_or_rollback(self, "ROLLBACK_METHOD")
            return res

        def close(self):
            # Finalize open tx ONLY AFTER super().close() succeeds!
            self._v5_direct_exec_depth += 1
            try:
                res = super().close()
            finally:
                self._v5_direct_exec_depth = max(0, self._v5_direct_exec_depth - 1)
            _STATE.on_conn_close(self)
            return res

    return _V5TrackedConnection


_DEFAULT_TRACKED_CONN = _make_tracked_conn_class(sqlite3.Connection)
_TRACKED_FACTORY_CACHE: Dict[Any, Any] = {sqlite3.Connection: _DEFAULT_TRACKED_CONN}


def _patched_sqlite_connect(*args, **kwargs):
    if not _STATE.active:
        return _ORIG_SQLITE_CONNECT(*args, **kwargs)
    factory = kwargs.get("factory")
    if factory is None:
        kwargs["factory"] = _DEFAULT_TRACKED_CONN
    elif isinstance(factory, type) and issubclass(factory, sqlite3.Connection):
        sub = _TRACKED_FACTORY_CACHE.get(factory)
        if sub is None:
            sub = _make_tracked_conn_class(factory)
            _TRACKED_FACTORY_CACHE[factory] = sub
        kwargs["factory"] = sub
    return _ORIG_SQLITE_CONNECT(*args, **kwargs)


def _patched_base_execute(self, sql: str, params=None):
    if not _STATE.active:
        return _ORIG_BASE_EXECUTE(self, sql, params)
    start_ts = time.perf_counter()
    try:
        in_tx_before = bool(self.conn.in_transaction)
    except Exception:
        in_tx_before = False
    _STATE.push_base_repo()
    try:
        cur = _ORIG_BASE_EXECUTE(self, sql, params)
    finally:
        _STATE.pop_base_repo()
    try:
        in_tx_after = bool(self.conn.in_transaction)
    except Exception:
        in_tx_after = in_tx_before
    try:
        lrid = cur.lastrowid
    except Exception:
        lrid = None
    _STATE.record_sql(
        self.conn,
        sql,
        params,
        "base_repo",
        in_tx_before,
        in_tx_after,
        stmt_start_ts=start_ts,
        lastrowid=lrid,
    )
    return cur


def _patched_base_executemany(self, sql: str, seq_of_params):
    if not _STATE.active:
        return _ORIG_BASE_EXECUTEMANY(self, sql, seq_of_params)
    start_ts = time.perf_counter()
    seq_list = seq_of_params if isinstance(seq_of_params, (list, tuple)) else list(seq_of_params)
    try:
        in_tx_before = bool(self.conn.in_transaction)
    except Exception:
        in_tx_before = False
    _STATE.push_base_repo()
    has_depth = hasattr(self.conn, "_v5_executemany_depth")
    if has_depth:
        self.conn._v5_executemany_depth += 1
    try:
        cur = _ORIG_BASE_EXECUTEMANY(self, sql, seq_list)
    finally:
        if has_depth:
            self.conn._v5_executemany_depth = max(0, self.conn._v5_executemany_depth - 1)
        _STATE.pop_base_repo()
    try:
        in_tx_after = bool(self.conn.in_transaction)
    except Exception:
        in_tx_after = in_tx_before
    sample = seq_list[0] if seq_list else None
    _STATE.record_sql(
        self.conn,
        sql,
        sample,
        "base_repo",
        in_tx_before,
        in_tx_after,
        is_many=True,
        many_count=len(seq_list),
        stmt_start_ts=start_ts,
    )
    return cur


def _patched_configure_connection(conn: sqlite3.Connection) -> None:
    _ORIG_CONFIGURE_CONN(conn)
    if _STATE.active:
        _STATE.register_conn(conn)
        if not isinstance(conn, _DEFAULT_TRACKED_CONN) and not hasattr(conn, "_v5_user_trace_cb"):
            def _fallback_trace(sql: str, _c=conn) -> None:
                if _STATE.active and _STATE.in_base_repo_depth() == 0:
                    try:
                        in_tx = bool(_c.in_transaction)
                    except sqlite3.Error:
                        in_tx = False
                    _STATE.record_sql(_c, sql, None, "trace_fallback", in_tx, in_tx)
            conn.set_trace_callback(_fallback_trace)


def _patched_open(file, mode="r", *args, **kwargs):
    if _STATE.active and not isinstance(file, int):
        if any(ch in str(mode) for ch in ("w", "a", "x", "+")):
            _STATE.record_tx_io("open", file, str(mode))
    return _ORIG_OPEN(file, mode, *args, **kwargs)


def _patched_os_replace(src, dst, *args, **kwargs):
    if _STATE.active:
        _STATE.record_tx_io("os.replace", dst, "replace")
    return _ORIG_OS_REPLACE(src, dst, *args, **kwargs)


def _patched_os_remove(path, *args, **kwargs):
    if _STATE.active:
        _STATE.record_tx_io("os.remove", path, "remove")
    return _ORIG_OS_REMOVE(path, *args, **kwargs)


def _patched_os_unlink(path, *args, **kwargs):
    if _STATE.active:
        _STATE.record_tx_io("os.unlink", path, "unlink")
    return _ORIG_OS_UNLINK(path, *args, **kwargs)


_OS_OPEN_WRITE_FLAGS = (
    getattr(os, "O_WRONLY", 1)
    | getattr(os, "O_RDWR", 2)
    | getattr(os, "O_CREAT", 0)
    | getattr(os, "O_TRUNC", 0)
    | getattr(os, "O_APPEND", 0)
)


def _patched_os_open(path, flags, *args, **kwargs):
    if _STATE.active and (flags & _OS_OPEN_WRITE_FLAGS):
        _STATE.record_tx_io("os.open", path, f"flags={flags}")
    return _ORIG_OS_OPEN(path, flags, *args, **kwargs)


def _patched_os_fsync(fd):
    if _STATE.active:
        _STATE.record_tx_io("os.fsync", f"fd:{fd}", "fsync")
    return _ORIG_OS_FSYNC(fd)


def _on_flask_request_started(sender, **extra):
    if not _STATE.active:
        return
    from flask import request as flask_request

    method = getattr(flask_request, "method", "") or ""
    path = getattr(flask_request, "path", "") or ""
    url_rule = getattr(flask_request, "url_rule", None)
    endpoint = str(url_rule.rule) if url_rule is not None else (getattr(flask_request, "endpoint", "") or path)

    # Check if RequestFrame already owns a req_id (WSGI envelope)
    frame = _CURRENT_LIFECYCLE_FRAME_FN() if _CURRENT_LIFECYCLE_FRAME_FN is not None else None
    if frame is not None:
        rid = getattr(frame, "_v5_req_id", None)
        if rid is None:
            rid = _STATE.next_req_id()
            frame._v5_req_id = rid
        _STATE.on_http_request_start(rid, method, path, endpoint)
        return

    rid = _STATE.next_req_id()
    _STATE.get_flask_req_stack().append(rid)
    _STATE.on_http_request_start(rid, method, path, endpoint)


def _on_flask_request_finished(sender, response, **extra):
    if not _STATE.active:
        return
    # If owned by RequestFrame, RequestFrame.finish() closes the scope AFTER post-teardown WSGI iteration!
    frame = _CURRENT_LIFECYCLE_FRAME_FN() if _CURRENT_LIFECYCLE_FRAME_FN is not None else None
    if frame is not None and getattr(frame, "_v5_req_id", None) is not None:
        return
    stk = _STATE.get_flask_req_stack()
    if stk:
        rid = stk.pop()
        _STATE.on_http_request_end(rid)


def _install_patches() -> None:
    global _PATCHED, _ORIG_BASE_EXECUTE, _ORIG_BASE_EXECUTEMANY, _ORIG_CONFIGURE_CONN
    global _ORIG_REQUEST_FRAME_INIT, _ORIG_REQUEST_FRAME_FINISH, _CURRENT_LIFECYCLE_FRAME_FN
    global _FLASK_SIGNALS_CONNECTED

    if _PATCHED:
        return
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)

    from flask import request_finished, request_started

    import core.infrastructure.sqlite_udf as sqlite_udf_mod
    from data.repositories.base_repo import BaseRepository

    _ORIG_BASE_EXECUTE = BaseRepository.execute
    _ORIG_BASE_EXECUTEMANY = BaseRepository.executemany
    _ORIG_CONFIGURE_CONN = sqlite_udf_mod.configure_connection

    BaseRepository.execute = _patched_base_execute
    BaseRepository.executemany = _patched_base_executemany
    sqlite_udf_mod.configure_connection = _patched_configure_connection
    sqlite3.connect = _patched_sqlite_connect
    builtins.open = _patched_open
    os.replace = _patched_os_replace
    os.remove = _patched_os_remove
    os.unlink = _patched_os_unlink
    os.open = _patched_os_open
    os.fsync = _patched_os_fsync

    # Hook (a): Flask signals
    request_started.connect(_on_flask_request_started, weak=False)
    request_finished.connect(_on_flask_request_finished, weak=False)
    _FLASK_SIGNALS_CONNECTED = True

    # Hook (b): WSGI RequestFrame (covers post-teardown response iteration & close; fail loud on wiring drift!)
    from web.bootstrap import workbench_request_lifecycle_state as lf_state

    _CURRENT_LIFECYCLE_FRAME_FN = lf_state.current_frame
    _ORIG_REQUEST_FRAME_INIT = lf_state.RequestFrame.__init__
    _ORIG_REQUEST_FRAME_FINISH = lf_state.RequestFrame.finish

    def _patched_frame_init(self, app, gate):
        _ORIG_REQUEST_FRAME_INIT(self, app, gate)
        if _STATE.active:
            self._v5_req_id = _STATE.next_req_id()

    def _patched_frame_finish(self):
        rid = getattr(self, "_v5_req_id", None)
        try:
            return _ORIG_REQUEST_FRAME_FINISH(self)
        finally:
            if rid is not None and _STATE.active:
                _STATE.on_http_request_end(rid)

    lf_state.RequestFrame.__init__ = _patched_frame_init
    lf_state.RequestFrame.finish = _patched_frame_finish

    _install_ast_code_probes()
    # Pre-load schema PK/UNIQUE + trigger write targets BEFORE activating SQLite hooks (zero reentrancy/deadlock!)
    _ensure_schema_metadata()
    _STATE.active = True
    _PATCHED = True


def _uninstall_patches() -> None:
    _STATE.active = False
    _uninstall_ast_code_probes()
    sqlite3.connect = _ORIG_SQLITE_CONNECT
    builtins.open = _ORIG_OPEN
    os.replace = _ORIG_OS_REPLACE
    os.remove = _ORIG_OS_REMOVE
    os.unlink = _ORIG_OS_UNLINK
    os.open = _ORIG_OS_OPEN
    os.fsync = _ORIG_OS_FSYNC
    if _ORIG_BASE_EXECUTE is not None:
        from data.repositories.base_repo import BaseRepository
        BaseRepository.execute = _ORIG_BASE_EXECUTE
        BaseRepository.executemany = _ORIG_BASE_EXECUTEMANY
    if _ORIG_CONFIGURE_CONN is not None:
        import core.infrastructure.sqlite_udf as sqlite_udf_mod
        sqlite_udf_mod.configure_connection = _ORIG_CONFIGURE_CONN
    if _FLASK_SIGNALS_CONNECTED:
        from flask import request_finished, request_started
        request_started.disconnect(_on_flask_request_started)
        request_finished.disconnect(_on_flask_request_finished)
    if _ORIG_REQUEST_FRAME_INIT is not None:
        from web.bootstrap import workbench_request_lifecycle_state as lf_state
        lf_state.RequestFrame.__init__ = _ORIG_REQUEST_FRAME_INIT
        lf_state.RequestFrame.finish = _ORIG_REQUEST_FRAME_FINISH


# =====================================================================
# Dynamic EQP Corpus (SQLite 3.35.5) with Strict Classification
# =====================================================================
def _boot_eqp_memory_db() -> sqlite3.Connection:
    from core.infrastructure.schema_declaration import load_schema_sql
    from core.infrastructure.sqlite_udf import configure_connection

    conn = _ORIG_SQLITE_CONNECT(":memory:")
    cfg_fn = _ORIG_CONFIGURE_CONN if _ORIG_CONFIGURE_CONN is not None else configure_connection
    cfg_fn(conn)
    # Boot directly from official bundled schema.sql (includes SchemaVersion + all tables/indexes/triggers/seeds).
    conn.executescript(load_schema_sql())
    return conn


def _run_eqp_for_select(
    conn: sqlite3.Connection, raw_sql: str, sample_params: Any
) -> Tuple[Optional[List[Tuple[int, int, str]]], Optional[str]]:
    eqp_sql = "EXPLAIN QUERY PLAN " + raw_sql
    if sample_params is not None:
        try:
            rows = conn.execute(eqp_sql, sample_params).fetchall()
            return [(int(r[0]), int(r[1]), str(r[-1])) for r in rows], None
        except sqlite3.Error:
            pass
    try:
        rows = conn.execute(eqp_sql).fetchall()
        return [(int(r[0]), int(r[1]), str(r[-1])) for r in rows], None
    except sqlite3.Error as first_err:
        try:
            named = _RE_NAMED_PARAM.findall(raw_sql)
            if named:
                bind = {n[1:]: "[1]" if "json" in n.lower() else 1 for n in named}
                rows = conn.execute(eqp_sql, bind).fetchall()
                return [(int(r[0]), int(r[1]), str(r[-1])) for r in rows], None
            qcount = raw_sql.count("?")
            if qcount > 0:
                bind_list = []
                for m in re.finditer(r"\?", raw_sql):
                    ctx = raw_sql[max(0, m.start() - 25) : m.start()].lower()
                    bind_list.append("[1]" if ("json_each" in ctx or "json_tree" in ctx) else 1)
                rows = conn.execute(eqp_sql, bind_list).fetchall()
                return [(int(r[0]), int(r[1]), str(r[-1])) for r in rows], None
        except sqlite3.Error as second_err:
            return None, f"{first_err} | fallback: {second_err}"
        return None, str(first_err)


def _classify_eqp_plan(
    rows: List[Tuple[int, int, str]],
    all_base_tables: Set[str],
    singleton_tables: Set[str],
) -> Dict[str, Any]:
    """Strictly separate base-table SCAN (no USING), LIST SUBQUERY full index scan,
    base-table AUTOMATIC INDEX, and subquery AUTOMATIC INDEX.
    """
    re_scan = re.compile(r"\bSCAN\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
    re_auto = re.compile(
        r"\bAUTOMATIC\s+(?:COVERING\s+)?(?:PARTIAL\s+)?INDEX\b", re.IGNORECASE
    )
    re_search_tbl = re.compile(
        r"\b(?:SEARCH|SCAN)\s+(?:TABLE\s+|SUBQUERY\s+)?([A-Za-z_][A-Za-z0-9_]*)",
        re.IGNORECASE,
    )

    list_subquery_ids: Set[int] = {
        rid for rid, _pid, detail in rows if "LIST SUBQUERY" in detail.upper()
    }
    # Build parent chain check for LIST SUBQUERY
    parent_of: Dict[int, int] = {rid: pid for rid, pid, _d in rows}

    def _under_list_subquery(rid: int) -> bool:
        cur = parent_of.get(rid, 0)
        seen = 0
        while cur and seen < 16:
            if cur in list_subquery_ids:
                return True
            cur = parent_of.get(cur, 0)
            seen += 1
        return False

    base_scans_no_using: List[str] = []
    list_subquery_index_scans: List[str] = []
    base_auto_indexes: List[str] = []
    subquery_auto_indexes: List[str] = []
    has_outer_temp_btree = False

    for rid, pid, detail in rows:
        up = detail.upper()
        if "TEMP B-TREE" in up and pid == 0:
            has_outer_temp_btree = True

        # Automatic index separation: base table vs subquery!
        if re_auto.search(detail):
            if "SUBQUERY" in up:
                subquery_auto_indexes.append(detail)
            else:
                m = re_search_tbl.search(detail)
                tbl = m.group(1) if m else ""
                if tbl in all_base_tables:
                    base_auto_indexes.append(f"{tbl}: {detail}")
                else:
                    subquery_auto_indexes.append(detail)

        # SCAN separation
        if up.startswith("SCAN ") or " SCAN TABLE " in up:
            if "SUBQUERY" in up or "CONSTANT" in up or "VIRTUAL TABLE" in up:
                continue
            m = re_scan.search(detail)
            if not m:
                continue
            tbl = m.group(1)
            if tbl not in all_base_tables or tbl in singleton_tables:
                continue
            if "USING " not in up:
                if tbl not in base_scans_no_using:
                    base_scans_no_using.append(tbl)
            elif _under_list_subquery(rid):
                # LIST SUBQUERY full index scan (e.g. preflight:131!)
                list_subquery_index_scans.append(f"{tbl}: {detail}")

    return {
        "eqp": [d for _, _, d in rows],
        "base_table_full_scans_no_using": base_scans_no_using,
        "list_subquery_full_index_scans": list_subquery_index_scans,
        "base_table_automatic_indexes": base_auto_indexes,
        "subquery_automatic_indexes": subquery_auto_indexes,
        "has_outer_temp_btree": has_outer_temp_btree,
    }


def _discover_eqp_schema_tables(eqp_conn: sqlite3.Connection) -> Tuple[Set[str], Set[str]]:
    all_base_tables: Set[str] = set()
    singleton_tables: Set[str] = set()
    for tname, create_sql in eqp_conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        all_base_tables.add(tname)
        raw_cols = eqp_conn.execute(f'PRAGMA table_info("{tname}")').fetchall()
        pk_cols = [r[1] for r in raw_cols if r[5] > 0]
        if common.is_singleton_table_ddl(pk_cols, create_sql):
            singleton_tables.add(tname)
    return all_base_tables, singleton_tables


def _analyze_and_write_report() -> None:
    # Flush any remaining open scopes/txs before uninstalling
    now = time.perf_counter()
    with _STATE.lock:
        for st in list(_STATE.conn_tx.values()):
            if st.tx_id is not None:
                _STATE._finalize_tx(st, now, "session_end")
        for sc in list(_STATE.active_scopes.values()):
            _STATE._finalize_scope(sc)
            _STATE._finalize_http_request_tear(sc, getattr(sc, "_write_seqs", []))
        _STATE.active_scopes.clear()

    _uninstall_patches()
    eqp_conn = _boot_eqp_memory_db()
    all_base_tables, singleton_tables = _discover_eqp_schema_tables(eqp_conn)

    # 1. Dynamic EQP Corpus (business SELECTs only)
    eqp_corpus: List[Dict[str, Any]] = []
    eqp_base_scans: List[Dict[str, Any]] = []
    eqp_list_subq_index_scans: List[Dict[str, Any]] = []
    eqp_base_auto_indexes: List[Dict[str, Any]] = []
    eqp_subq_auto_indexes: List[Dict[str, Any]] = []
    eqp_outer_temp_btrees: List[Dict[str, Any]] = []
    eqp_errors: List[Dict[str, Any]] = []
    eqp_ok_count = 0

    for sql_norm, meta in sorted(_STATE.sql_corpus.items(), key=lambda kv: -kv[1]["count"]):
        if meta["op"] != "SELECT" or meta["prod_count"] == 0:
            continue
        rows, err = _run_eqp_for_select(eqp_conn, meta["raw_sql_sample"], meta["sample_params"])
        top_cs = [cs for cs, _ in meta["callsites"].most_common(5)]
        top_sids = [sid for sid, _ in meta["stack_ids"].most_common(3)]
        if err is not None or rows is None:
            eqp_errors.append({
                "sql_norm": sql_norm[:400],
                "count": meta["prod_count"],
                "callsites": top_cs,
                "error": err,
            })
            continue
        eqp_ok_count += 1
        cls = _classify_eqp_plan(rows, all_base_tables, singleton_tables)
        item = {
            "sql_norm": sql_norm[:500],
            "prod_count": meta["prod_count"],
            "total_count": meta["count"],
            "in_tx_count": meta["in_tx_count"],
            "callsites": top_cs,
            "stack_ids": top_sids,
            **cls,
        }
        eqp_corpus.append(item)
        if cls["base_table_full_scans_no_using"]:
            eqp_base_scans.append(item)
        if cls["list_subquery_full_index_scans"]:
            eqp_list_subq_index_scans.append(item)
        if cls["base_table_automatic_indexes"]:
            eqp_base_auto_indexes.append(item)
        if cls["subquery_automatic_indexes"]:
            eqp_subq_auto_indexes.append(item)
        if cls["has_outer_temp_btree"]:
            eqp_outer_temp_btrees.append(item)
    eqp_conn.close()

    # 2. Same-request / same-tx dup SQL
    dup_true_list = sorted(
        _STATE.dup_true_agg.values(),
        key=lambda x: (-int(x["is_cross_callsite"]), -x["dup_event_count"]),
    )
    dup_legit_list = sorted(
        _STATE.dup_legit_agg.values(),
        key=lambda x: -x["dup_event_count"],
    )
    dup_autocommit_cues_list = sorted(
        _STATE.dup_autocommit_reread_cues.values(),
        key=lambda x: -x["dup_event_count"],
    )

    # 3. N+1 varying params (SELECT vs DML)
    n1_select_list = sorted(
        _STATE.n1_select_agg.values(),
        key=lambda x: (-x["max_count_in_scope"], -x["total_executions"]),
    )
    n1_dml_list = sorted(
        _STATE.n1_dml_agg.values(),
        key=lambda x: (-x["max_count_in_scope"], -x["total_executions"]),
    )

    # 4. Cross-snapshot tear (strictly separated: confirmed tear vs tear_candidates vs clues vs verified protocol controls)
    tear_confirmed_list = sorted(
        _STATE.tear_confirmed_agg.values(), key=lambda x: -x["request_count"]
    )
    tear_candidates_list = sorted(
        _STATE.tear_candidates_agg.values(), key=lambda x: -x["request_count"]
    )
    tear_explicit_list = sorted(
        _STATE.tear_explicit_agg.values(), key=lambda x: -x["request_count"]
    )
    tear_unwrapped_list = sorted(
        _STATE.tear_unwrapped_agg.values(), key=lambda x: -x["request_count"]
    )
    tear_legit_protocol_list = sorted(
        _STATE.tear_legit_protocol_agg.values(), key=lambda x: -x["request_count"]
    )
    bulk_executemany_list = sorted(
        _STATE.bulk_executemany_agg.values(), key=lambda x: -x["total_rows_batched"]
    )

    # 5. Tx write-then-reread (schema PK/UNIQUE exact match vs non-PK group column cues vs table-level)
    tx_wr_km_list = []
    for rec in sorted(_STATE.tx_wr_key_matched.values(), key=lambda x: -x["count"]):
        item = dict(rec)
        item["tests"] = sorted(item["tests"])
        tx_wr_km_list.append(item)
    tx_wr_gc_list = []
    for rec in sorted(_STATE.tx_wr_group_col_cues.values(), key=lambda x: -x["count"]):
        item = dict(rec)
        item["tests"] = sorted(item["tests"])
        tx_wr_gc_list.append(item)
    tx_wr_tbl_list = []
    for rec in sorted(_STATE.tx_wr_table_only.values(), key=lambda x: -x["count"]):
        item = dict(rec)
        item["tests"] = sorted(item["tests"])
        tx_wr_tbl_list.append(item)

    # 6. Tx file I/O (product-frame attributed!)
    tx_io_list = []
    for rec in sorted(_STATE.tx_file_io.values(), key=lambda x: -x["count"]):
        item = dict(rec)
        item["tests"] = sorted(item["tests"])
        tx_io_list.append(item)

    # 7. Write tx lock-hold duration leaderboard (PURE production finalized txs ONLY; fixture_involved separated!)
    top_txs = sorted(_STATE.write_tx_records, key=lambda x: -x["tx_elapsed_ms"])[:50]
    top_fixture_txs = sorted(_STATE.fixture_involved_write_tx_records, key=lambda x: -x["tx_elapsed_ms"])[:50]
    excluded_txs = sorted(_STATE.excluded_write_tx_records, key=lambda x: -x["tx_elapsed_ms"])[:50]
    by_cs_lock = []
    for cs, agg in _STATE.write_tx_by_callsite.items():
        durs = sorted(agg["durations_sample"])
        p95 = durs[int(0.95 * (len(durs) - 1))] if durs else 0.0
        by_cs_lock.append({
            "top_callsite": cs,
            "tx_count": agg["tx_count"],
            "max_ms": round(agg["max_ms"], 3),
            "max_begin_wait_ms": round(agg.get("max_begin_wait_ms", 0.0), 3),
            "avg_ms": round(agg["total_ms"] / agg["tx_count"], 3) if agg["tx_count"] else 0.0,
            "p95_ms": round(p95, 3),
            "total_ms": round(agg["total_ms"], 3),
            "max_sql_count": agg["max_sql_count"],
            "tables_written": sorted(agg["tables_written"]),
            "sample_stack_id": agg["sample_stack_id"],
            "sample_test": agg["sample_test"],
        })
    by_cs_lock.sort(key=lambda x: -x["max_ms"])

    # 8. Empirical Mock-vs-Real Test Classification (STRICTLY bound to call-phase product SQL!)
    emp_counts = Counter()
    tests_classified: Dict[str, Dict[str, Any]] = {}
    for nodeid, trec in sorted(_STATE.test_records.items()):
        has_call_prod_sql = trec.get("call_phase_prod_sql", 0) > 0
        has_call_http = trec.get("call_phase_http_req_count", 0) > 0
        if has_call_http and has_call_prod_sql:
            cls_name = "real_http_db"
        elif has_call_prod_sql:
            cls_name = "real_service_db"
        else:
            cls_name = "pure_unit_or_mock"
        emp_counts[cls_name] += 1
        tests_classified[nodeid] = {
            **trec,
            "executed_call_phase_prod_sql": has_call_prod_sql,
            "setup_teardown_prod_sql": max(0, trec.get("prod_sql_count", 0) - trec.get("call_phase_prod_sql", 0)),
            "empirical_class": cls_name,
        }

    # 9. AST __code__ Targeted Value Probe Report
    ast_probe_results: List[Dict[str, Any]] = []
    for sid, meta in sorted(_STATE.ast_probe_sites.items()):
        kind = meta["kind"]
        row: Dict[str, Any] = dict(meta)
        if kind == "param":
            st = _STATE.ast_probe_param_stats.get(sid)
            if st is None:
                row["executed"] = False
            else:
                row["executed"] = True
                row["total_calls"] = st["total_calls"]
                row["by_val_kind"] = dict(st["by_val_kind"])
                row["none_by_caller_kind"] = dict(st["none_by_caller_kind"])
                row["none_caller_locs"] = dict(st["none_caller_locs"].most_common(10))
                row["non_none_by_caller_kind"] = dict(st["non_none_by_caller_kind"])
                row["non_none_caller_locs"] = dict(st["non_none_caller_locs"].most_common(10))
                row["mock_or_test_class_callers"] = dict(st["mock_or_test_class_callers"].most_common(10))
                row["sample_tests_with_none"] = st["sample_tests_with_none"]
        elif kind == "guard":
            st = _STATE.ast_probe_guard_stats.get(sid)
            if st is None:
                row["executed"] = False
            else:
                row["executed"] = True
                row["true_count"] = st["true_count"]
                row["false_count"] = st["false_count"]
                row["true_by_caller_kind"] = dict(st["true_by_caller_kind"])
                row["false_by_caller_kind"] = dict(st["false_by_caller_kind"])
                row["true_caller_locs"] = dict(st["true_caller_locs"].most_common(10))
                row["false_caller_locs"] = dict(st["false_caller_locs"].most_common(10))
                row["sample_true_tests"] = st["sample_true_tests"]
                row["sample_false_tests"] = st["sample_false_tests"]
        elif kind == "ternary":
            st = _STATE.ast_probe_ternary_stats.get(sid)
            if st is None:
                row["executed"] = False
            else:
                row["executed"] = True
                row["true_arm_count"] = st["true_arm_count"]
                row["false_arm_count"] = st["false_arm_count"]
                row["true_by_caller_kind"] = dict(st["true_by_caller_kind"])
                row["false_by_caller_kind"] = dict(st["false_by_caller_kind"])
        elif kind == "except":
            st = _STATE.ast_probe_except_stats.get(sid)
            if st is None:
                row["executed"] = False
            else:
                row["executed"] = True
                row["total_caught"] = st["total_caught"]
                row["exc_types"] = dict(st["exc_types"])
                row["by_caller_kind"] = dict(st["by_caller_kind"])
                row["sample_tests"] = st["sample_tests"]
        ast_probe_results.append(row)

    executed_test_files = sorted(_STATE.executed_test_files)
    per_file_ast_verified = all(
        _STATE.selected_per_file.get(rel, 0) >= ast_min
        and _STATE.executed_per_file.get(rel, 0) >= ast_min
        for rel in common.V5_TEST_FILES
        for ast_min in (max(1, common.count_ast_test_defs(rel)),)
    )
    full_suite_verified = (
        _STATE.raw_args_exact_files
        and _STATE.no_filter_flags
        and per_file_ast_verified
        and _STATE.tests_deselected == 0
        and _STATE.tests_selected > 0
        and _STATE.tests_run == _STATE.tests_selected
        and _STATE.tests_passed > 0
        and _STATE.tests_failed == 0
        and set(executed_test_files) == set(common.V5_TEST_FILES)
    )

    report = {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed_seconds": round(time.time() - _STATE.started_at, 2),
            "python_version": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "stack_direction": "outermost_product_entry -> ... -> innermost_product_leaf",
            "tests_collected": _STATE.tests_collected,
            "tests_selected": _STATE.tests_selected,
            "tests_deselected": _STATE.tests_deselected,
            "raw_args_exact_files": _STATE.raw_args_exact_files,
            "no_filter_flags": _STATE.no_filter_flags,
            "per_file_ast_verified": per_file_ast_verified,
            "executed_test_files": executed_test_files,
            "full_suite_verified": full_suite_verified,
            "tests_run": _STATE.tests_run,
            "tests_passed": _STATE.tests_passed,
            "tests_failed": _STATE.tests_failed,
            "tests_skipped": _STATE.tests_skipped,
            "http_requests_observed": _STATE._req_counter,
            "physical_txs_observed": _STATE._tx_counter,
            "write_txs_finalized": len(_STATE.write_tx_records),
            "interned_call_stacks": len(_STATE.id_to_stack),
        },
        "summary": {
            "raw_trace_events_total": _STATE.raw_trace_events,
            "filtered_noise_counts": dict(_STATE.filtered_counts),
            "business_sql_total": _STATE.business_sql_total,
            "business_by_op": dict(_STATE.business_by_op),
            "business_by_via": dict(_STATE.business_by_via),
            "business_by_scope_kind": dict(_STATE.business_by_scope_kind),
            "distinct_normalized_business_sqls": len(_STATE.sql_corpus),
            "distinct_prod_select_sqls": eqp_ok_count + len(eqp_errors),
            "eqp_analyzed_ok": eqp_ok_count,
            "eqp_errors": len(eqp_errors),
            "eqp_base_table_full_scans_no_using": len(eqp_base_scans),
            "eqp_list_subquery_full_index_scans": len(eqp_list_subq_index_scans),
            "eqp_base_table_automatic_indexes": len(eqp_base_auto_indexes),
            "eqp_subquery_automatic_indexes": len(eqp_subq_auto_indexes),
            "eqp_outer_temp_btrees": len(eqp_outer_temp_btrees),
            "same_request_dup_true_patterns": len(dup_true_list),
            "same_request_dup_true_cross_callsite_patterns": sum(1 for x in dup_true_list if x["is_cross_callsite"]),
            "same_request_dup_true_raw_events": _STATE.dup_true_raw_events,
            "same_request_dup_legit_patterns": len(dup_legit_list),
            "same_request_dup_legit_raw_events": _STATE.dup_legit_raw_events,
            "same_request_dup_autocommit_reread_cues_patterns": len(dup_autocommit_cues_list),
            "same_request_dup_autocommit_reread_cues_raw_events": _STATE.dup_autocommit_reread_raw_events,
            "n_plus_1_select_hotspots": len(n1_select_list),
            "n_plus_1_dml_hotspots": len(n1_dml_list),
            "bulk_executemany_dml_callsites": len(bulk_executemany_list),
            "cross_snapshot_tear_confirmed_patterns": len(tear_confirmed_list),
            "cross_snapshot_tear_candidates_patterns": len(tear_candidates_list),
            "cross_snapshot_tear_explicit_clue_patterns": len(tear_explicit_list),
            "cross_snapshot_tear_unwrapped_clue_patterns": len(tear_unwrapped_list),
            "cross_snapshot_tear_legit_protocol_controls": len(tear_legit_protocol_list),
            "tx_write_reread_key_matched_patterns": len(tx_wr_km_list),
            "tx_write_reread_group_col_cues_patterns": len(tx_wr_gc_list),
            "tx_write_reread_table_only_patterns": len(tx_wr_tbl_list),
            "savepoint_evicted_writes": _STATE.savepoint_evicted_writes,
            "tx_file_io_product_patterns": len(tx_io_list),
            "write_tx_prod_finalized": len(_STATE.write_tx_records),
            "write_tx_fixture_involved": len(_STATE.fixture_involved_write_tx_records),
            "write_tx_excluded_session_end_or_fixture": len(_STATE.excluded_write_tx_records),
            "empirical_test_counts": dict(emp_counts),
            "ast_probe_targets_installed": sum(1 for x in _STATE.ast_probe_setup_log if x.get("install_status") == "installed"),
            "ast_probe_targets_skipped_closure": sum(1 for x in _STATE.ast_probe_setup_log if x.get("install_status") == "skipped_closure"),
            "ast_probe_targets_failed": sum(1 for x in _STATE.ast_probe_setup_log if x.get("install_status") == "failed"),
            "ast_probe_sites_total": len(ast_probe_results),
            "ast_probe_sites_executed": sum(1 for x in ast_probe_results if x.get("executed")),
        },
        "v5_dyn_same_request_dup_sql": {
            "true_same_request_dup": dup_true_list,
            "legit_recheck_after_write_or_lock": dup_legit_list,
            "autocommit_reread_cues": dup_autocommit_cues_list,
        },
        "v5_dyn_n_plus_1_varying_params": {
            "select_hotspots": n1_select_list,
            "dml_hotspots": n1_dml_list,
            "bulk_executemany_dml": bulk_executemany_list,
        },
        "v5_dyn_cross_snapshot_tear": {
            "confirmed_cross_snapshot_tear": tear_confirmed_list,
            "tear_candidates": tear_candidates_list,
            "explicit_multi_tx_read_clue": tear_explicit_list,
            "unwrapped_multi_snapshot_read_clue": tear_unwrapped_list,
            "legit_protocol_negative_controls": tear_legit_protocol_list,
        },
        "v5_dyn_tx_write_then_reread": {
            "key_matched": tx_wr_km_list,
            "group_col_reread_cues": tx_wr_gc_list,
            "table_level_unmatched": tx_wr_tbl_list,
        },
        "v5_dyn_tx_file_io": tx_io_list,
        "v5_dyn_tx_lock_duration": {
            "top_transactions": top_txs,
            "by_top_callsite": by_cs_lock[:50],
            "fixture_involved_transactions": top_fixture_txs,
            "excluded_session_end_or_fixture_transactions": excluded_txs,
        },
        "v5_dyn_eqp": {
            "base_table_full_scans_no_using": eqp_base_scans,
            "list_subquery_full_index_scans": eqp_list_subq_index_scans,
            "base_table_automatic_indexes": eqp_base_auto_indexes,
            "subquery_automatic_indexes": eqp_subq_auto_indexes,
            "outer_temp_btrees": eqp_outer_temp_btrees[:100],
            "eqp_errors": eqp_errors[:50],
            "corpus": eqp_corpus,
        },
        "v5_empirical_test_classification": {
            "counts": dict(emp_counts),
            "tests": tests_classified,
        },
        "v5_ast_code_value_probe": {
            "setup_log": _STATE.ast_probe_setup_log,
            "sites": ast_probe_results,
        },
        "call_stack_intern": _STATE.id_to_stack,
    }

    out_path = os.environ.get("V5_UNIFIED_DYNAMIC_OUT") or OUT_PATH
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with _ORIG_OPEN(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


# =====================================================================
# Pytest Hooks
# =====================================================================
def pytest_configure(config):
    _install_patches()


def _compute_cov_context_key(item) -> str:
    """Compute exact coverage.py dynamic_context=test_function string for a pytest item."""
    obj = getattr(item, "obj", None)
    if obj is None:
        return ""
    mod_name = getattr(obj, "__module__", "") or ""
    qualname = getattr(obj, "__qualname__", "") or getattr(obj, "__name__", "")
    # coverage.py uses full module.__name__ (pytest loads test modules under stem or package name)
    if mod_name and qualname:
        return f"{mod_name}.{qualname}"
    return qualname


def pytest_runtest_setup(item):
    _STATE.current_test = item.nodeid
    _STATE.current_phase = "setup"
    with _STATE.lock:
        trec = _STATE._ensure_test_record(item.nodeid)
        trec["cov_context_key"] = _compute_cov_context_key(item)


def pytest_runtest_call(item):
    _STATE.current_test = item.nodeid
    _STATE.current_phase = "call"
    # Inspect funcargs for mocks / stubs / monkeypatch
    funcargs = getattr(item, "funcargs", None) or {}
    mock_names: List[str] = []
    for k, v in funcargs.items():
        if isinstance(v, unittest.mock.Base) or type(v).__module__.startswith("unittest.mock"):
            mock_names.append(k)
    if mock_names:
        with _STATE.lock:
            trec = _STATE._ensure_test_record(item.nodeid)
            trec["passed_mock_arg_count"] += len(mock_names)
            trec["mock_arg_names"].extend(mock_names)


def pytest_runtest_teardown(item, nextitem):
    _STATE.current_test = item.nodeid
    _STATE.current_phase = "teardown"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    raw_args = [str(a) for a in config.args]
    _STATE.raw_args_exact_files = common.is_exact_v5_test_args(raw_args)
    _STATE.no_filter_flags = (
        not bool(getattr(config.option, "keyword", ""))
        and not bool(getattr(config.option, "markexpr", ""))
        and not bool(getattr(config.option, "lf", False))
    )
    _STATE.selected_per_file = Counter(
        common.normalize_rel(item.nodeid.split("::", 1)[0])
        for item in items
    )
    _STATE.tests_selected = len(items)
    _STATE.tests_collected = _STATE.tests_selected + _STATE.tests_deselected


def pytest_deselected(items):
    _STATE.tests_deselected += len(items)
    _STATE.tests_collected = _STATE.tests_selected + _STATE.tests_deselected


def pytest_runtest_logreport(report):
    if report.when == "call":
        _STATE.tests_run += 1
        node_file = common.normalize_rel(report.nodeid.split("::", 1)[0])
        if node_file:
            _STATE.executed_test_files.add(node_file)
            _STATE.executed_per_file[node_file] += 1
        outcome = "passed" if report.passed else ("failed" if report.failed else "skipped")
        if report.passed:
            _STATE.tests_passed += 1
        elif report.failed:
            _STATE.tests_failed += 1
        elif report.skipped:
            _STATE.tests_skipped += 1
        with _STATE.lock:
            trec = _STATE._ensure_test_record(report.nodeid)
            trec["outcome"] = outcome
    elif report.when == "setup" and report.skipped:
        _STATE.tests_run += 1
        _STATE.tests_skipped += 1
        node_file = common.normalize_rel(report.nodeid.split("::", 1)[0])
        if node_file:
            _STATE.executed_test_files.add(node_file)
            _STATE.executed_per_file[node_file] += 1
        with _STATE.lock:
            trec = _STATE._ensure_test_record(report.nodeid)
            trec["outcome"] = "skipped"
    elif report.when == "setup" and report.failed:
        _STATE.tests_run += 1
        _STATE.tests_failed += 1
        node_file = common.normalize_rel(report.nodeid.split("::", 1)[0])
        if node_file:
            _STATE.executed_test_files.add(node_file)
            _STATE.executed_per_file[node_file] += 1
        with _STATE.lock:
            trec = _STATE._ensure_test_record(report.nodeid)
            trec["outcome"] = "setup_failed"


def pytest_runtest_logfinish(nodeid, location):
    _STATE.current_test = "<session>"
    _STATE.current_phase = "session"


def pytest_sessionfinish(session, exitstatus):
    _analyze_and_write_report()
