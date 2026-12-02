"""公共底座：只读加载仓库路径、A/B 分栏集合与 AST 工具。"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

sys.dont_write_bytecode = True

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _discover_repo_root() -> str:
    env_root = os.environ.get("APS_V5_REPO_ROOT")
    if env_root:
        return os.path.abspath(env_root)
    cur = SCRIPT_DIR
    for _ in range(8):
        if os.path.isfile(os.path.join(cur, "pyproject.toml")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.abspath(os.path.join(SCRIPT_DIR, "..", "..", "..", ".."))


def ensure_external_out_dir(out_dir: str, repo_root: str) -> str:
    abs_out = os.path.abspath(out_dir)
    real_repo = os.path.normcase(os.path.realpath(repo_root))
    real_out = os.path.normcase(os.path.realpath(abs_out))
    if real_out == real_repo or real_out.startswith(real_repo + os.sep):
        raise ValueError(
            f"APS_V5_AUDIT_OUT_DIR must be outside REPO_ROOT ({repo_root}), got: {abs_out}"
        )
    return abs_out


REPO_ROOT = _discover_repo_root()
OUT_DIR = ensure_external_out_dir(
    os.environ.get("APS_V5_AUDIT_OUT_DIR", "/tmp/aps_full_ast_audit"),
    REPO_ROOT,
)
os.makedirs(OUT_DIR, exist_ok=True)


def resolve_node_bin() -> str:
    env_node = os.environ.get("APS_V5_NODE_BIN")
    if env_node:
        return env_node
    found = shutil.which("node")
    if found:
        return found
    return "node"


def resolve_ts_path() -> str:
    env_ts = os.environ.get("APS_V5_TS_PATH")
    if env_ts:
        return env_ts
    candidates: List[str] = []
    node_bin = resolve_node_bin()
    if os.path.isabs(node_bin):
        node_real = os.path.realpath(node_bin)
        node_prefix = os.path.dirname(os.path.dirname(node_real))
        candidates.extend([
            os.path.join(node_prefix, "lib", "node_modules", "@sourcegraph", "scip-python", "node_modules", "typescript"),
            os.path.join(node_prefix, "lib", "node_modules", "typescript"),
        ])
    candidates.append(os.path.join(REPO_ROOT, "node_modules", "typescript"))
    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    return "typescript"


if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.path_roles import PRODUCTION, iter_files, iter_role_files  # noqa: E402

FRONTEND_ROOT = "frontend/workbench/app"
FRONTEND_SUFFIXES = (".js", ".jsx")

# Single source of truth for the 35-file V5 unified dynamic test suite.
V5_TEST_FILES: Tuple[str, ...] = (
    # HTTP lifecycle & commands
    "tests/workbench/test_request_lifecycle_http.py",
    "tests/workbench/test_commands.py",
    # Scheduling jobs, preflight, adoption, decision, history
    "tests/workbench/test_run_jobs_atomic.py",
    "tests/workbench/test_preflight_api.py",
    "tests/workbench/test_run_candidate_adoption_atomic.py",
    "tests/workbench/test_run_decision_api.py",
    "tests/workbench/test_decision_history_api.py",
    "tests/workbench/test_scheduling_preferences.py",
    "tests/workbench/test_adoption_source_read_reuse.py",
    "tests/workbench/test_run_runtime.py",
    # Dashboard
    "tests/workbench/test_dashboard_api.py",
    "tests/workbench/test_dashboard_analysis_pages.py",
    "tests/workbench/test_dashboard_analysis_projection.py",
    "tests/workbench/test_dashboard_read_reuse.py",
    # Batch / Outsourcing / Process / Material / Resource / Execution / Trial
    "tests/workbench/test_batch_actions.py",
    "tests/workbench/test_batch_list_summary.py",
    "tests/workbench/test_outsourcing_atomic.py",
    "tests/workbench/test_process_collection_api.py",
    "tests/workbench/test_process_file_api_transactions.py",
    "tests/workbench/test_material_api.py",
    "tests/workbench/test_resource_api.py",
    "tests/workbench/test_resource_projection.py",
    "tests/workbench/test_field_workspace_api.py",
    "tests/workbench/test_execution_ledger_commands.py",
    "tests/workbench/test_trial_adoption_api.py",
    "tests/workbench/test_trial_validation.py",
    # Scheduler / Algorithm
    "tests/algorithm/test_schedule_persistence_auto_assign_contract.py",
    "tests/algorithm/test_sgs_priority_pruning.py",
    "tests/algorithm/test_operation_effort.py",
    # Calendar / Maintenance / Config / Plan-vs-Actual
    "tests/calendar_maintenance/test_calendar_effective_segments.py",
    "tests/calendar_maintenance/test_freeze_window_bounds.py",
    "tests/calendar_maintenance/test_exit_backup_maintenance.py",
    "tests/workbench/test_system_maintenance_restore.py",
    "tests/config/test_config_field_spec_contract.py",
    "tests/scheduler_analysis/test_plan_vs_actual_review.py",
)


def is_exact_v5_test_args(raw_args: Sequence[str]) -> bool:
    """Return True iff CLI/pytest targets contain zero `::` nodeids and normalize strictly to `V5_TEST_FILES`."""
    return (
        all("::" not in a for a in raw_args)
        and [normalize_rel(a) for a in raw_args] == list(V5_TEST_FILES)
    )


def count_ast_test_defs(rel_path: str) -> int:
    """Count top-level and test-class `def test_*` / `async def test_*` definitions (excluding nested defs)."""
    tree = ast.parse(read_source(rel_path), filename=rel_path)
    count = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            count += 1
        elif isinstance(node, ast.ClassDef) and (
            node.name.startswith("Test")
            or any(
                (isinstance(base, ast.Name) and base.id == "TestCase")
                or (isinstance(base, ast.Attribute) and base.attr == "TestCase")
                for base in node.bases
            )
        ):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                    count += 1
    return count

def is_singleton_table_ddl(pk_cols: Sequence[str], create_sql: str) -> bool:
    """True singleton check: the schema's only singleton form is a single-column PK pinned by `CHECK(pk = 1)`
    (`SchemaVersion.id`, `WorkbenchCalendarDefaults.singleton`, `WorkbenchExecutionLedgerClock.singleton`).
    ScheduleVersionSeq inserts 1 row per version and is NOT a singleton.
    """
    return len(pk_cols) == 1 and bool(
        re.search(rf"\bCHECK\s*\(\s*{re.escape(pk_cols[0])}\s*=\s*1\s*\)", create_sql, re.IGNORECASE)
    )


DERIVED_IDENTITY_KEY_COL: Dict[str, str] = {
    "WorkbenchEntityRefs": "entity_key",
    "WorkbenchPlanSourceRefs": "source_key",
}

_RE_TRIG_KIND_EQ = re.compile(r"\bkind\s*=\s*'([^']+)'", re.IGNORECASE)


def _split_top_level_sql_args(expr: str) -> List[str]:
    """Split a comma-separated SQL VALUES(...) body respecting nested parens and string literals."""
    items: List[str] = []
    buf: List[str] = []
    depth = 0
    in_quote = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_quote = False
        else:
            if ch == "'":
                in_quote = True
                buf.append(ch)
            elif ch == "(":
                depth += 1
                buf.append(ch)
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
                i += 1
                continue
            else:
                buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def extract_trigger_entity_kinds(trig_sql: str, target_table: str) -> Set[str]:
    """Extract literal `kind` values written/filtered for `target_table` inside a SQLite trigger DDL."""
    kinds: Set[str] = set()
    body_m = re.search(r"\bBEGIN\b(.*)\bEND\b", trig_sql, re.IGNORECASE | re.DOTALL)
    body = body_m.group(1) if body_m else trig_sql
    tbl_esc = re.escape(target_table)
    rx_write_stmt = re.compile(
        rf"\b(?:INSERT(?:\s+OR\s+[A-Z]+)?\s+INTO|UPDATE(?:\s+OR\s+[A-Z]+)?)\s+[\"`\[]?{tbl_esc}[\"`\]]?\b",
        re.IGNORECASE,
    )
    rx_insert_hdr = re.compile(
        rf"\bINSERT(?:\s+OR\s+[A-Z]+)?\s+INTO\s+[\"`\[]?{tbl_esc}[\"`\]]?\s*\(([^)]+)\)\s*VALUES\s*\(",
        re.IGNORECASE | re.DOTALL,
    )
    for stmt in body.split(";"):
        if not rx_write_stmt.search(stmt):
            continue
        for km in _RE_TRIG_KIND_EQ.finditer(stmt):
            kinds.add(km.group(1))
        for im in rx_insert_hdr.finditer(stmt):
            cols = [c.strip().strip('"`[]').lower() for c in im.group(1).split(",")]
            if "kind" not in cols:
                continue
            k_idx = cols.index("kind")
            vals = _split_top_level_sql_args(stmt[im.end():])
            if k_idx < len(vals):
                v = vals[k_idx]
                if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
                    kinds.add(v[1:-1].replace("''", "'"))
    return kinds


def parse_git_status_porcelain_z(raw: bytes) -> List[Tuple[str, str]]:
    """Parse NUL-delimited `git status --porcelain -z` output into `(xy_code, utf8_rel_path)` pairs.
    Never applies git octal quoting, so non-ASCII (e.g. Chinese) paths decode cleanly as UTF-8.
    """
    entries: List[Tuple[str, str]] = []
    parts = raw.split(b"\0")
    i = 0
    n = len(parts)
    while i < n:
        rec = parts[i]
        if not rec or len(rec) < 4:
            i += 1
            continue
        code = rec[:2].decode("utf-8", errors="surrogateescape")
        path_part = rec[3:].decode("utf-8", errors="surrogateescape").replace("\\", "/")
        entries.append((code, path_part))
        # In `-z` format, renames/copies (`R`/`C`) emit a second NUL-terminated original-path field.
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            i += 2
        else:
            i += 1
    return entries


def list_git_untracked_files(
    repo_root: str = REPO_ROOT,
    exclude: Tuple[str, ...] = ("static/workbench/app/main.js",),
) -> List[str]:
    """Return sorted unescaped UTF-8 relative paths of all untracked files via `git status --porcelain -z`."""
    proc_status = subprocess.run(
        [
            "git",
            "-C",
            repo_root,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        ],
        capture_output=True,
        check=True,
    )
    excluded = set(exclude)
    untracked: Set[str] = set()
    for code, path_part in parse_git_status_porcelain_z(proc_status.stdout):
        if code == "??" and path_part and path_part not in excluded:
            untracked.add(path_part)
    return sorted(untracked)


def _git_diff_name_only_z(repo_root: str, ref: str) -> Optional[List[str]]:
    """Run `git diff -z --name-only <ref>` and decode NUL-separated UTF-8 relative paths without quoting."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            repo_root,
            "--no-optional-locks",
            "diff",
            "-z",
            "--name-only",
            ref,
            "--",
            ":!static/workbench/app/main.js",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    paths: List[str] = []
    for chunk in proc.stdout.split(b"\0"):
        if not chunk:
            continue
        p = chunk.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        if p:
            paths.append(p)
    return paths


def load_w1_w4_changed_set() -> Set[str]:
    """返回 W1..W4（相对 refs/backups/deferred-w0，若该 ref 不可用则回退既有基线 + HEAD diff）
    已改动文件 + 当前工作区全部未跟踪文件（git status --porcelain -z --untracked-files=all）的并集。
    全部路径均为未转义 UTF-8 相对路径。
    """
    cache_path = os.path.join(OUT_DIR, "w1_w4_changed_files_v5.txt")
    changed: Set[str] = set()

    # 1. Tracked diff vs refs/backups/deferred-w0 (or fallback to v4 baseline + HEAD diff)
    diff_paths = _git_diff_name_only_z(REPO_ROOT, "refs/backups/deferred-w0")
    if diff_paths is not None:
        changed.update(diff_paths)
    else:
        for fallback_file in ("w1_w4_changed_files_v4.txt", "w1_w4_changed_files.txt"):
            fp = os.path.join(OUT_DIR, fallback_file)
            if os.path.isfile(fp):
                with open(fp, encoding="utf-8") as fh:
                    for line in fh:
                        p = line.strip().replace("\\", "/")
                        if p:
                            changed.add(p)
                break
        head_paths = _git_diff_name_only_z(REPO_ROOT, "HEAD")
        if head_paths is not None:
            changed.update(head_paths)

    # 2. Untracked files from `git status --porcelain -z --untracked-files=all` (unescaped UTF-8!)
    changed.update(list_git_untracked_files(REPO_ROOT))

    sorted_paths = sorted(changed)
    with open(cache_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(sorted_paths) + ("\n" if sorted_paths else ""))
    return changed


def normalize_rel(path: str) -> str:
    p = path.replace("\\", "/")
    prefix = REPO_ROOT.rstrip("/") + "/"
    if p.startswith(prefix):
        return p[len(prefix):]
    if p.startswith("./"):
        return p[2:]
    return p


def bucket_of(rel_path: str, changed_set: Set[str]) -> str:
    return "A" if normalize_rel(rel_path) in changed_set else "B"


def prod_py_files() -> List[str]:
    return iter_role_files(REPO_ROOT, (PRODUCTION,), (".py",))


def script_py_files() -> List[str]:
    return iter_files(REPO_ROOT, ("scripts",), (".py",))


def frontend_js_files() -> List[str]:
    return iter_files(REPO_ROOT, (FRONTEND_ROOT,), FRONTEND_SUFFIXES)


def read_source(rel_path: str) -> str:
    with open(os.path.join(REPO_ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def snippet_at(lines: List[str], lineno: int, max_len: int = 160) -> str:
    if 1 <= lineno <= len(lines):
        text = lines[lineno - 1].strip()
        return text[:max_len] + ("..." if len(text) > max_len else "")
    return ""


def parse_with_parents(rel_path: str, source: Optional[str] = None) -> Tuple[ast.Module, List[str]]:
    text = read_source(rel_path) if source is None else source
    tree = ast.parse(text, filename=rel_path)
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            child._parent = node  # type: ignore[attr-defined]
    return tree, text.splitlines()


def enclosing_qualname(node: ast.AST) -> str:
    parts: List[str] = []
    cur = node
    while hasattr(cur, "_parent"):
        cur = cur._parent  # type: ignore[attr-defined]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(cur.name)
    if not parts:
        return "<module>"
    return ".".join(reversed(parts))


def save_json(name: str, data: Any) -> str:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    return path


def load_json(name: str) -> Any:
    path = os.path.join(OUT_DIR, name)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
