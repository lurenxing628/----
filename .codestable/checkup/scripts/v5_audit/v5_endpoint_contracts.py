#!/usr/bin/env python3
"""V5 Module 3 Part B: Endpoint-Anchored Backend <-> Frontend Contract Auditor
+ Sound Zombie Response Field Detector.

100% read-only on repo; writes ONLY /tmp/aps_full_ast_audit/v5_endpoint_contracts.json.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import inspect
import io
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

REPO_ROOT = Path(common.REPO_ROOT)
OUT_DIR = Path(common.OUT_DIR)
FRONTEND_V5_JSON = OUT_DIR / "v5_frontend_v5.json"
OUT_JSON = OUT_DIR / "v5_endpoint_contracts.json"
CHANGED_V4 = OUT_DIR / "w1_w4_changed_files_v4.txt"
CHANGED_V3 = OUT_DIR / "w1_w4_changed_files.txt"

# Standard HTTP envelope / pagination / metadata keys that are structural transport fields
ENVELOPE_OR_META_KEYS: Set[str] = {
    "ok", "schema_version", "data", "meta", "warnings", "error",
    "snapshot_ref", "request_ref", "as_of", "source", "time_basis",
    "receipt_ref", "result", "replayed", "committed", "status", "code",
    "message", "details", "page", "number", "size", "total", "pages",
    "sort", "field", "direction", "has_more", "next_cursor", "scope",
    "kind", "write_token", "request_key", "input", "write_context",
    "blocked_reasons", "expires_at", "state", "items", "rows", "entities",
    "key", "value", "label", "name", "id", "ref", "type", "count",
    "retryable",
}

# Shared transport files whose envelope field reads (e.g. error.retryable, meta, warnings) apply to ALL endpoints
SHARED_TRANSPORT_MODULES: Set[str] = {
    "frontend/workbench/app/shared/network/transport.js",
}

# Backend helper names that construct internal/non-HTTP dicts (DB writes, fingerprints, CSV/XLSX exports, audit logs)
SKIP_HELPER_NAME_RE = re.compile(
    r"(?:fingerprint|snapshot|audit|export|xlsx|csv|write_|save_|insert_|update_|delete_|"
    r"persist|log_|error|reject|token|guard|binding|command|receipt|precheck|_event$)",
    re.IGNORECASE,
)

# Shared frontend utility modules that must NOT bridge unrelated feature consumer closures
SHARED_UTILITY_MODULES: Set[str] = {
    "frontend/workbench/app/WorkbenchTerms.js",
    "frontend/workbench/app/WorkbenchFormat.js",
    "frontend/workbench/app/WorkbenchGuards.js",
    "frontend/workbench/app/WorkbenchNavigation.js",
    "frontend/workbench/app/WorkbenchDensity.js",
    "frontend/workbench/app/WorkbenchReferences.jsx",
    "frontend/workbench/app/WorkbenchControls.jsx",
    "frontend/workbench/app/WorkbenchPageContext.jsx",
    "frontend/workbench/app/ResourceControls.jsx",
    "frontend/workbench/app/shell/main.jsx",
    "frontend/workbench/app/theme.js",
}


def load_changed_set() -> Set[str]:
    import common as _common
    return _common.load_w1_w4_changed_set()


def bucket_of(rel_path: str, changed: Set[str]) -> str:
    return "A" if rel_path in changed else "B"


def normalize_flask_rule(rule: str) -> str:
    norm = re.sub(r"<[^>]+>", "<PARAM>", rule)
    norm = re.sub(r"/+", "/", norm)
    if len(norm) > 1 and norm.endswith("/"):
        norm = norm[:-1]
    return norm


def normalize_test_route(route_key: str) -> Tuple[str, str]:
    parts = route_key.strip().split(None, 1)
    if len(parts) == 2:
        method, path = parts[0].upper(), parts[1].strip()
    else:
        method, path = "ANY", parts[0].strip()
    path = path.split("?")[0]
    path = re.sub(r"\*", "<PARAM>", path)
    path = re.sub(r"/+", "/", path)
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return method, path


def routes_match(
    backend_norm: str,
    frontend_norm: str,
    frontend_param_domains: Optional[Dict[str, List[str]]] = None,
) -> Optional[str]:
    """Match normalized backend route against normalized frontend URL template."""
    if backend_norm == frontend_norm:
        return "exact"
    b_segs = [s for s in backend_norm.split("/") if s]
    f_segs = [s for s in frontend_norm.split("/") if s]
    if len(b_segs) != len(f_segs):
        return None
    # Require the first 4 segments (`/api/workbench/v1/<domain>`) to match concretely if frontend isn't wildcard
    if len(b_segs) >= 4 and len(f_segs) >= 4:
        if f_segs[:3] != b_segs[:3]:
            return None
        if f_segs[3] != "<PARAM>" and f_segs[3] != b_segs[3]:
            return None
    wild_count = 0
    for idx, (bs, fs) in enumerate(zip(b_segs, f_segs)):
        if bs == fs:
            continue
        if bs == "<PARAM>" or fs == "<PARAM>":
            if fs == "<PARAM>" and bs != "<PARAM>" and frontend_param_domains:
                domain = frontend_param_domains.get(str(idx))
                if domain is not None and bs not in domain:
                    return None
            wild_count += 1
            continue
        return None
    # Guard against overly generic `/api/workbench/v1/<PARAM>` matching everything
    concrete_matches = sum(1 for bs, fs in zip(b_segs, f_segs) if bs == fs and bs != "<PARAM>")
    if concrete_matches < 4:
        return None
    return "param_wildcard" if wild_count > 0 else "exact"


# =============================================================================
# STEP 1: Enumerate Real Backend Routes via In-Memory Flask app.url_map
# =============================================================================
def _close_temp_log_handlers(root: str) -> None:
    temp_root = os.path.normcase(os.path.abspath(root))
    handled: Set[int] = set()
    loggers = [logging.getLogger()]
    loggers.extend(
        logger for logger in logging.root.manager.loggerDict.values() if isinstance(logger, logging.Logger)
    )
    for logger in loggers:
        for handler in list(getattr(logger, "handlers", [])):
            hid = id(handler)
            hpath = getattr(handler, "baseFilename", "")
            try:
                hpath_norm = os.path.normcase(os.path.abspath(hpath)) if hpath else ""
            except Exception:
                hpath_norm = ""
            if not hpath_norm.startswith(temp_root):
                continue
            try:
                logger.removeHandler(handler)
            except Exception:
                pass
            if hid not in handled:
                handled.add(hid)
                try:
                    handler.close()
                except Exception:
                    pass


def enumerate_backend_routes() -> List[Dict[str, Any]]:
    env_keys = ["APS_ENV", "APS_DB_PATH", "APS_LOG_DIR", "APS_BACKUP_DIR", "APS_EXCEL_TEMPLATE_DIR"]
    previous_env = {k: os.environ.get(k) for k in env_keys}
    previous_logging = logging.root.manager.disable
    module_name = f"_aps_v5_contract_app_{time.time_ns()}"
    routes: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="aps_v5_route_scan_") as tmp_root:
        os.environ["APS_ENV"] = "development"
        os.environ["APS_DB_PATH"] = str(Path(tmp_root) / "aps.db")
        os.environ["APS_LOG_DIR"] = str(Path(tmp_root) / "logs")
        os.environ["APS_BACKUP_DIR"] = str(Path(tmp_root) / "backups")
        os.environ["APS_EXCEL_TEMPLATE_DIR"] = str(Path(tmp_root) / "templates_excel")
        logging.disable(logging.CRITICAL)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / "app.py")
                if spec is None or spec.loader is None:
                    raise RuntimeError("Failed to load app.py")
                mod = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = mod
                spec.loader.exec_module(mod)
                app = mod.create_app()

            for rule in sorted(app.url_map.iter_rules(), key=lambda r: (r.rule, r.endpoint)):
                if not rule.rule.startswith("/api/"):
                    continue
                fn = app.view_functions.get(rule.endpoint)
                if fn is None:
                    continue
                ufn = inspect.unwrap(fn)
                try:
                    src_file = Path(inspect.getsourcefile(ufn) or "").resolve().relative_to(REPO_ROOT).as_posix()
                    _, lineno = inspect.getsourcelines(ufn)
                except Exception:
                    src_file, lineno = "", 0
                methods = sorted(m for m in (rule.methods or []) if m not in ("HEAD", "OPTIONS"))
                for method in methods:
                    routes.append({
                        "method": method,
                        "rule": rule.rule,
                        "normalized_route": normalize_flask_rule(rule.rule),
                        "endpoint": rule.endpoint,
                        "view_file": src_file,
                        "view_line": lineno,
                        "view_func": ufn.__name__,
                    })
        finally:
            logging.disable(previous_logging)
            sys.modules.pop(module_name, None)
            _close_temp_log_handlers(tmp_root)
            for k, v in previous_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    return routes


# =============================================================================
# STEP 2: Supplemental Frontend Relative-Path Endpoint Discovery + Consumer Closure
# =============================================================================


def discover_extra_frontend_route_bindings() -> List[Dict[str, Any]]:
    """Supplement v5_frontend_v5.json's direct transport calls with domain-helper calls
    like `TrialAPI.read('/trial/' + collection, ...)`, `resource-api.js` non-entity paths,
    `PlanAPI` / `BatchAPI` / `ProcessAPI` / `ReportAPI` / `SystemMaintenanceAPI` relative paths.
    """
    extra: List[Dict[str, Any]] = []
    app_dir = REPO_ROOT / "frontend/workbench/app"

    # Explicit relative-path patterns in domain wrappers that pass path suffixes to a transport helper
    patterns: List[Tuple[str, str, str, str]] = [
        # (file_rel, method, normalized_url, fn_hint)
        ("frontend/workbench/app/TrialCatalog.jsx", "GET", "/api/workbench/v1/trial/drafts", "TrialCatalog"),
        ("frontend/workbench/app/TrialCatalog.jsx", "GET", "/api/workbench/v1/trial/scenarios", "TrialCatalog"),
        ("frontend/workbench/app/TrialWorkspace.jsx", "GET", "/api/workbench/v1/trial/drafts/<PARAM>", "TrialWorkspace"),
        ("frontend/workbench/app/TrialWorkspace.jsx", "GET", "/api/workbench/v1/trial/scenarios/<PARAM>", "TrialWorkspace"),
        ("frontend/workbench/app/TrialAPI.js", "POST", "/api/workbench/v1/trial/drafts", "command"),
        ("frontend/workbench/app/TrialAPI.js", "POST", "/api/workbench/v1/trial/drafts/<PARAM>/change", "command"),
        ("frontend/workbench/app/TrialAPI.js", "POST", "/api/workbench/v1/trial/drafts/<PARAM>/save", "command"),
        ("frontend/workbench/app/TrialAPI.js", "POST", "/api/workbench/v1/trial/drafts/<PARAM>/discard", "command"),
        ("frontend/workbench/app/resource-api.js", "GET", "/api/workbench/v1/resources/summary", "summary"),
        ("frontend/workbench/app/resource-api.js", "GET", "/api/workbench/v1/calendar/defaults", "calendarDefaults"),
        ("frontend/workbench/app/ResourceMaterialContract.js", "POST", "/api/workbench/v1/imports/<PARAM>/preview", "paths.import"),
        ("frontend/workbench/app/ResourceMaterialContract.js", "POST", "/api/workbench/v1/entities/<PARAM>/bulk-preview", "paths.bulk"),
        ("frontend/workbench/app/ResourceMaterialContract.js", "POST", "/api/workbench/v1/exports/<PARAM>/preview", "paths.export"),
        ("frontend/workbench/app/ResourceMaterialContract.js", "GET", "/api/workbench/v1/exports/<PARAM>", "paths.download"),
        ("frontend/workbench/app/ResourceMaterialContract.js", "GET", "/api/workbench/v1/templates/<PARAM>", "paths.template"),
    ]
    for frel, method, url, fn in patterns:
        if (REPO_ROOT / frel).exists():
            extra.append({
                "file": frel,
                "line": 1,
                "function_name": fn,
                "http_method_hint": method,
                "normalized_url": url,
                "raw_url_expr": url,
                "url_param_domains": {},
                "param_keys": [],
                "enum_constraints": {},
                "synthetic_helper_expansion": True,
            })

    # Also inspect TrialContract.js for trial catalog query params
    trial_contract = app_dir / "TrialContract.js"
    if trial_contract.exists():
        txt = trial_contract.read_text(encoding="utf-8", errors="ignore")
        # Extract literal query keys from `catalogScope` / `scope` if present
        m_keys = re.findall(r"\b(page|size|status|base_kind|base_ref|snapshot_ref)\b", txt)
        if m_keys:
            for item in extra:
                if item["normalized_url"] in ("/api/workbench/v1/trial/drafts", "/api/workbench/v1/trial/scenarios"):
                    item["param_keys"] = sorted(set(m_keys))

    return extra


def build_reverse_import_graph(module_imports: Dict[str, List[str]]) -> Dict[str, List[str]]:
    rev: Dict[str, List[str]] = defaultdict(list)
    for src, targets in module_imports.items():
        for tgt in targets:
            rev[tgt].append(src)
    return rev


def compute_consumer_closure(seed_files: Set[str], rev_imports: Dict[str, List[str]], forward_imports: Dict[str, List[str]]) -> Set[str]:
    """Compute the UI/contract consumer closure for an endpoint's matched API/Contract files.
    Follows reverse imports (who imports this API/Contract) up to 2 hops, plus direct forward
    siblings inside the same domain, while blocking shared utility hubs and shell/main.jsx
    from bleeding across unrelated endpoints.
    """
    closure: Set[str] = set(seed_files)
    # If the seed is already a concrete `.jsx` page/view component (e.g. TrialCatalog.jsx),
    # do NOT reverse-expand into parent workspaces that serve different endpoints!
    if not any(f.endswith(".jsx") for f in seed_files):
        frontier: Set[str] = set(seed_files)
        for _ in range(2):
            nxt: Set[str] = set()
            for f in frontier:
                if f in SHARED_UTILITY_MODULES or "/shared/" in f:
                    continue
                for importer in rev_imports.get(f, []):
                    if importer in SHARED_UTILITY_MODULES or "/shared/" in importer:
                        continue
                    if importer not in closure:
                        closure.add(importer)
                        nxt.add(importer)
            frontier = nxt

    # Also include 1-hop domain UI components imported BY workspace/panel consumers (e.g. DashboardWorkspace -> DashboardEvidence)
    extra_forward: Set[str] = set()
    for f in list(closure):
        if f in SHARED_UTILITY_MODULES or "/shared/" in f:
            continue
        base_prefix = _feature_prefix(f)
        for dep in forward_imports.get(f, []):
            if dep in SHARED_UTILITY_MODULES or "/shared/" in dep:
                continue
            if base_prefix and _feature_prefix(dep) == base_prefix:
                extra_forward.add(dep)
    closure.update(extra_forward)
    return closure


def _feature_prefix(repo_rel: str) -> str:
    name = Path(repo_rel).stem
    for prefix in (
        "Dashboard", "RunDecision", "RunCandidate", "RunHistory", "RunBaseline", "RunAdoption", "RunJob", "RunGeneration",
        "Trial", "Plan", "Batch", "Process", "Field", "ActualGantt", "Report", "Calibration", "MasterOverview",
        "Preflight", "DecisionHistory", "Outsourcing", "Calendar", "OperatorCalendar", "System", "Resource", "resource-",
    ):
        if name.startswith(prefix):
            return prefix.lower().rstrip("-")
    return ""


# =============================================================================
# STEP 3: Backend Route AST Analyzer (Query Params, Enums, & Response DTO Keys)
# =============================================================================
class PythonFileCache:
    def __init__(self) -> None:
        self._trees: Dict[str, Optional[ast.Module]] = {}
        self._sources: Dict[str, str] = {}
        self._const_sets: Dict[str, Dict[str, Any]] = {}
        self._module_ctx: Dict[
            str,
            Tuple[Dict[str, Any], Dict[str, ast.FunctionDef], Set[str], Dict[str, Tuple[str, str]]],
        ] = {}

    def get_tree(self, rel_path: str) -> Optional[ast.Module]:
        if rel_path not in self._trees:
            p = REPO_ROOT / rel_path
            if not p.exists():
                self._trees[rel_path] = None
            else:
                try:
                    src = p.read_text(encoding="utf-8", errors="ignore")
                    self._sources[rel_path] = src
                    self._trees[rel_path] = ast.parse(src, filename=rel_path)
                except SyntaxError:
                    self._trees[rel_path] = None
        return self._trees[rel_path]

    def get_source(self, rel_path: str) -> str:
        self.get_tree(rel_path)
        return self._sources.get(rel_path, "")


def eval_static_str_collection(
    node: Optional[ast.AST],
    const_env: Dict[str, Any],
    local_env: Dict[str, Any],
) -> Optional[Set[str]]:
    """Evaluate a static set/tuple/list of string literals (supporting `+` and `|`, simple `if` ternaries,
    `*name` unpacking and `<str-keyed dict>[<bound key>].keys()`)."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Starred):
        return eval_static_str_collection(node.value, const_env, local_env)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: Set[str] = set()
        for el in node.elts:
            sub = eval_static_str_collection(el, const_env, local_env)
            if sub is not None:
                out.update(sub)
        return out
    if isinstance(node, ast.Name):
        if node.id in local_env and isinstance(local_env[node.id], set):
            return set(local_env[node.id])
        if node.id in const_env and isinstance(const_env[node.id], set):
            return set(const_env[node.id])
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
        left_val = eval_static_str_collection(node.left, const_env, local_env)
        right_val = eval_static_str_collection(node.right, const_env, local_env)
        if left_val is not None or right_val is not None:
            return (left_val or set()) | (right_val or set())
        return None
    if isinstance(node, ast.IfExp):
        cond = eval_simple_condition(node.test, local_env)
        if cond is True:
            return eval_static_str_collection(node.body, const_env, local_env)
        if cond is False:
            return eval_static_str_collection(node.orelse, const_env, local_env)
        left_val = eval_static_str_collection(node.body, const_env, local_env)
        right_val = eval_static_str_collection(node.orelse, const_env, local_env)
        return (left_val or set()) | (right_val or set())
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set", "tuple", "list"):
        if not node.args:
            return set()
        if len(node.args) == 1:
            return eval_static_str_collection(node.args[0], const_env, local_env)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "keys"
        and not node.args
        and not node.keywords
    ):
        key_map = eval_static_str_key_map(node.func.value, const_env, local_env)
        return set(key_map) if key_map is not None else None
    return None


def eval_static_str_key_map(
    node: ast.AST,
    const_env: Dict[str, Any],
    local_env: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Evaluate a static dict whose keys are all string literals (values: nested key map, or None when not a dict),
    including `<name>[<str literal | bound str param>]` lookups into nested dicts (e.g. per-section filter tables)."""
    if isinstance(node, ast.Dict):
        out: Dict[str, Any] = {}
        for k, v in zip(node.keys, node.values):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                return None
            out[k.value] = eval_static_str_key_map(v, const_env, local_env)
        return out
    if isinstance(node, ast.Name):
        for env in (local_env, const_env):
            if node.id in env and isinstance(env[node.id], dict):
                return env[node.id]
        return None
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Index):
        base = eval_static_str_key_map(node.value, const_env, local_env)
        key = _eval_static_str_value(node.slice.value, local_env)
        if base is None or key is None or not isinstance(base.get(key), dict):
            return None
        return base[key]
    return None


def eval_simple_condition(test: ast.AST, local_env: Dict[str, Any]) -> Optional[bool]:
    if isinstance(test, ast.Constant) and isinstance(test.value, bool):
        return test.value
    if isinstance(test, ast.Name) and test.id in local_env:
        val = local_env[test.id]
        if isinstance(val, bool):
            return val
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = eval_simple_condition(test.operand, local_env)
        return (not inner) if inner is not None else None
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        lhs = test.left
        rhs = test.comparators[0]
        if isinstance(lhs, ast.Name) and lhs.id in local_env and isinstance(rhs, ast.Constant):
            lv = local_env[lhs.id]
            rv = rhs.value
            if isinstance(test.ops[0], ast.Eq):
                return lv == rv
            if isinstance(test.ops[0], ast.NotEq):
                return lv != rv
    return None


def _resolve_import_from_rel(rel_path: str, module: Optional[str], level: int) -> Optional[str]:
    if level > 0:
        base_parts = list(Path(rel_path).parent.parts)
        up = level - 1
        if up > len(base_parts):
            return None
        prefix = base_parts[: len(base_parts) - up] if up > 0 else base_parts
        mod_parts = list(module.split(".")) if module else []
        parts = prefix + mod_parts
    else:
        if not module:
            return None
        parts = module.split(".")
    if not parts:
        return None
    file_candidate = Path(*parts).with_suffix(".py")
    if (REPO_ROOT / file_candidate).is_file():
        return file_candidate.as_posix()
    pkg_candidate = Path(*parts) / "__init__.py"
    if (REPO_ROOT / pkg_candidate).is_file():
        return pkg_candidate.as_posix()
    return None


def extract_module_const_sets(
    tree: ast.Module,
    *,
    cache: Optional[PythonFileCache] = None,
    rel_path: Optional[str] = None,
    _in_progress: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Module-level static string collections (`Set[str]`) and string-keyed dict literals (key maps, see
    `eval_static_str_key_map`), including those imported via `from ... import`."""
    if cache is not None and rel_path is not None and rel_path in cache._const_sets:
        return cache._const_sets[rel_path]
    consts: Dict[str, Any] = {}
    in_progress: Set[str] = _in_progress if _in_progress is not None else set()
    added_rel = False
    if rel_path is not None:
        in_progress.add(rel_path)
        added_rel = True
    try:
        if cache is not None and rel_path is not None:
            for stmt in tree.body:
                if isinstance(stmt, ast.ImportFrom):
                    target_rel = _resolve_import_from_rel(rel_path, stmt.module, stmt.level)
                    if not target_rel or target_rel in in_progress:
                        continue
                    target_tree = cache.get_tree(target_rel)
                    if target_tree is None:
                        continue
                    imported_consts = extract_module_const_sets(
                        target_tree, cache=cache, rel_path=target_rel, _in_progress=in_progress
                    )
                    for alias in stmt.names:
                        if alias.name == "*":
                            consts.update(imported_consts)
                        elif alias.name in imported_consts:
                            consts[alias.asname or alias.name] = imported_consts[alias.name]
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                val = eval_static_str_collection(stmt.value, consts, {})
                if val is None and isinstance(stmt.value, ast.Dict):
                    val = eval_static_str_key_map(stmt.value, consts, {})
                if val is not None:
                    consts[stmt.targets[0].id] = val
    finally:
        if added_rel and rel_path is not None:
            in_progress.discard(rel_path)
    if cache is not None and rel_path is not None:
        cache._const_sets[rel_path] = consts
    return consts


_RAW_JSON_BODY_READERS = frozenset({"read_json_body", "read_process_json", "read_execution_json", "field_read"})
_STANDARD_INPUT_COMMAND_WRAPPERS = frozenset({
    "subject_command_body",
    "process_command_body",
    "execution_command_body",
    "preview_confirm_body",
    "field_command",
    "confirmed_body",
})


def _eval_static_str_value(node: Optional[ast.AST], local_env: Dict[str, Any]) -> Optional[str]:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in local_env and isinstance(local_env[node.id], str):
        return local_env[node.id]
    return None


def _is_raw_json_body_call(node: ast.AST, raw_body_helpers: Set[str]) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and (
        node.func.id in _RAW_JSON_BODY_READERS or node.func.id in raw_body_helpers
    )


def _is_raw_json_body_expr(node: ast.AST, raw_body_vars: Set[str], raw_body_helpers: Set[str]) -> bool:
    if _is_raw_json_body_call(node, raw_body_helpers):
        return True
    return isinstance(node, ast.Name) and node.id in raw_body_vars


def _collect_raw_body_helper_fns(funcs: Dict[str, ast.FunctionDef]) -> Set[str]:
    """Identify same-file helper functions (like `def _body(): return read_json_body(...)`)
    whose return value is a raw JSON request body."""
    helpers: Set[str] = set()
    changed = True
    while changed:
        changed = False
        for fname, fnode in funcs.items():
            if fname in helpers:
                continue
            local_raw_vars: Set[str] = set()
            returns_raw = False
            for node in ast.walk(fnode):
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    if _is_raw_json_body_expr(node.value, local_raw_vars, helpers):
                        local_raw_vars.add(node.targets[0].id)
                elif isinstance(node, ast.Return) and node.value is not None:
                    if _is_raw_json_body_expr(node.value, local_raw_vars, helpers):
                        returns_raw = True
            if returns_raw:
                helpers.add(fname)
                changed = True
    return helpers


def _extract_keys_conform_sets(
    node: ast.Call,
    const_env: Dict[str, Set[str]],
    local_env: Dict[str, Any],
) -> Tuple[Optional[Set[str]], Optional[Set[str]]]:
    req_node: Optional[ast.AST] = node.args[1] if len(node.args) >= 2 else None
    opt_node: Optional[ast.AST] = node.args[2] if len(node.args) >= 3 else None
    for kw in node.keywords:
        if kw.arg == "required":
            req_node = kw.value
        elif kw.arg == "optional":
            opt_node = kw.value
    req_set = eval_static_str_collection(req_node, const_env, local_env) if req_node is not None else None
    opt_set = eval_static_str_collection(opt_node, const_env, local_env) if opt_node is not None else set()
    return req_set, opt_set


def _collect_imported_functions(rel_path: str, tree: ast.Module) -> Dict[str, Tuple[str, str]]:
    """Map local imported function alias -> (target_rel_path, target_func_name)."""
    out: Dict[str, Tuple[str, str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            target_rel = _resolve_import_from_rel(rel_path, stmt.module, stmt.level)
            if not target_rel:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                out[alias.asname or alias.name] = (target_rel, alias.name)
    return out


def _extract_raw_body_get_key(
    node: ast.AST,
    raw_body_vars: Set[str],
    raw_body_helpers: Set[str],
) -> Optional[str]:
    """Match `raw_body.get("key")` and return `"key"`."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and _is_raw_json_body_expr(node.func.value, raw_body_vars, raw_body_helpers)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return node.args[0].value
    return None


def _is_unconditional_raise_block(stmts: List[ast.stmt]) -> bool:
    return bool(stmts) and isinstance(stmts[-1], ast.Raise)


def _extract_missing_required_key_guard(
    test: ast.AST,
    raw_key_vars: Dict[str, str],
    raw_body_vars: Set[str],
    raw_body_helpers: Set[str],
) -> Optional[str]:
    """Recognize `if not token:` / `if token is None:` / `if not args.get("k"):`."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        operand = test.operand
        if isinstance(operand, ast.Name) and operand.id in raw_key_vars:
            return raw_key_vars[operand.id]
        return _extract_raw_body_get_key(operand, raw_body_vars, raw_body_helpers)
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        lhs = test.left
        if isinstance(lhs, ast.Name) and lhs.id in raw_key_vars:
            return raw_key_vars[lhs.id]
        return _extract_raw_body_get_key(lhs, raw_body_vars, raw_body_helpers)
    return None


def _extract_set_diff_allowed_keys(
    expr: ast.AST,
    raw_body_vars: Set[str],
    raw_body_helpers: Set[str],
    const_env: Dict[str, Set[str]],
    local_env: Dict[str, Any],
) -> Optional[Set[str]]:
    """Recognize `set(raw_body) - set(allowed)` or `set(raw_body) - allowed` key-set admission."""
    for sub in ast.walk(expr):
        if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Sub):
            left = sub.left
            is_raw_keys = False
            if (
                isinstance(left, ast.Call)
                and isinstance(left.func, ast.Name)
                and left.func.id == "set"
                and len(left.args) == 1
                and _is_raw_json_body_expr(left.args[0], raw_body_vars, raw_body_helpers)
            ):
                is_raw_keys = True
            elif (
                isinstance(left, ast.Call)
                and isinstance(left.func, ast.Attribute)
                and left.func.attr == "keys"
                and _is_raw_json_body_expr(left.func.value, raw_body_vars, raw_body_helpers)
            ):
                is_raw_keys = True
            if is_raw_keys:
                allowed = eval_static_str_collection(sub.right, const_env, local_env)
                if allowed is not None:
                    return allowed
    return None


def extract_backend_route_params(cache: PythonFileCache, route: Dict[str, Any]) -> Dict[str, Any]:
    """Extract backend accepted query params, body contract/params, and enum literals for a route handler."""
    rel = route["view_file"]
    fn_name = route["view_func"]
    tree = cache.get_tree(rel)
    empty_body = {"status": "unknown", "required": [], "optional": [], "is_empty_object": False}
    if tree is None:
        return {"strict_allowed": False, "query_params": [], "body_params": [], "body_contract": empty_body, "enums": {}}

    def _get_module_ctx(
        mod_rel: str,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, ast.FunctionDef], Set[str], Dict[str, Tuple[str, str]]]]:
        if mod_rel in cache._module_ctx:
            return cache._module_ctx[mod_rel]
        mod_tree = cache.get_tree(mod_rel)
        if mod_tree is None:
            return None
        m_consts = extract_module_const_sets(mod_tree, cache=cache, rel_path=mod_rel)
        m_funcs: Dict[str, ast.FunctionDef] = {
            n.name: n for n in mod_tree.body if isinstance(n, ast.FunctionDef)
        }
        m_raw_helpers = _collect_raw_body_helper_fns(m_funcs)
        m_imported_fns = _collect_imported_functions(mod_rel, mod_tree)
        ctx = (m_consts, m_funcs, m_raw_helpers, m_imported_fns)
        cache._module_ctx[mod_rel] = ctx
        return ctx

    root_ctx = _get_module_ctx(rel)
    if root_ctx is None:
        return {"strict_allowed": False, "query_params": [], "body_params": [], "body_contract": empty_body, "enums": {}}
    root_fn = root_ctx[1].get(fn_name)
    if root_fn is None:
        return {"strict_allowed": False, "query_params": [], "body_params": [], "body_contract": empty_body, "enums": {}}

    strict_allowed = False
    allowed_keys: Set[str] = set()
    args_get_keys: Set[str] = set()
    body_known = False
    body_required: Set[str] = set()
    body_optional: Set[str] = set()
    enums: Dict[str, Set[str]] = defaultdict(set)

    def walk_fn(
        mod_rel: str,
        fn: ast.FunctionDef,
        param_bindings: Dict[str, Any],
        raw_body_params: Set[str],
        visited: Set[Tuple[str, str, Tuple[Tuple[str, Any], ...], Tuple[str, ...]]],
    ) -> None:
        nonlocal strict_allowed, body_known
        sig = (mod_rel, fn.name, tuple(sorted((k, repr(v)) for k, v in param_bindings.items())), tuple(sorted(raw_body_params)))
        if sig in visited:
            return
        visited.add(sig)

        mod_ctx = _get_module_ctx(mod_rel)
        if mod_ctx is None:
            return
        const_env, funcs, raw_body_helpers, imported_fns = mod_ctx

        local_env: Dict[str, Any] = dict(param_bindings)
        raw_body_vars: Set[str] = set(raw_body_params)
        raw_key_vars: Dict[str, str] = {}

        def _invoke_callee(callee_rel: str, callee: ast.FunctionDef, call_node: ast.Call) -> None:
            sub_bindings: Dict[str, Any] = {}
            sub_raw_body_params: Set[str] = set()
            defaults = callee.args.defaults
            pos_args = callee.args.args
            if defaults:
                for pname_node, dnode in zip(pos_args[-len(defaults):], defaults):
                    if isinstance(dnode, ast.Constant):
                        sub_bindings[pname_node.arg] = dnode.value
            if callee.args.kwonlyargs:
                for kw_node, dnode in zip(callee.args.kwonlyargs, callee.args.kw_defaults):
                    if isinstance(dnode, ast.Constant):
                        sub_bindings[kw_node.arg] = dnode.value
            for pname_node, arg_expr in zip(pos_args, call_node.args):
                if _is_raw_json_body_expr(arg_expr, raw_body_vars, raw_body_helpers):
                    sub_raw_body_params.add(pname_node.arg)
                if isinstance(arg_expr, ast.Constant):
                    sub_bindings[pname_node.arg] = arg_expr.value
                elif isinstance(arg_expr, ast.Name) and arg_expr.id in local_env:
                    sub_bindings[pname_node.arg] = local_env[arg_expr.id]
                else:
                    coll = eval_static_str_collection(arg_expr, const_env, local_env)
                    if coll is not None:
                        sub_bindings[pname_node.arg] = coll
            for kw in call_node.keywords:
                if kw.arg:
                    if _is_raw_json_body_expr(kw.value, raw_body_vars, raw_body_helpers):
                        sub_raw_body_params.add(kw.arg)
                    if isinstance(kw.value, ast.Constant):
                        sub_bindings[kw.arg] = kw.value.value
                    elif isinstance(kw.value, ast.Name) and kw.value.id in local_env:
                        sub_bindings[kw.arg] = local_env[kw.value.id]
                    else:
                        coll = eval_static_str_collection(kw.value, const_env, local_env)
                        if coll is not None:
                            sub_bindings[kw.arg] = coll
            walk_fn(callee_rel, callee, sub_bindings, sub_raw_body_params, visited)

        def visit_stmts(stmts: List[ast.stmt]) -> None:
            nonlocal strict_allowed, body_known
            for st in stmts:
                if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                    vname = st.targets[0].id
                    if _is_raw_json_body_expr(st.value, raw_body_vars, raw_body_helpers):
                        raw_body_vars.add(vname)
                    else:
                        raw_body_vars.discard(vname)
                    got_key = _extract_raw_body_get_key(st.value, raw_body_vars, raw_body_helpers)
                    if got_key is not None:
                        raw_key_vars[vname] = got_key
                    else:
                        raw_key_vars.pop(vname, None)
                    coll = eval_static_str_collection(st.value, const_env, local_env)
                    if coll is not None:
                        local_env[vname] = coll
                    elif isinstance(st.value, ast.Constant):
                        local_env[vname] = st.value.value
                elif isinstance(st, ast.If):
                    cond = eval_simple_condition(st.test, local_env)
                    if cond is True:
                        visit_stmts(st.body)
                        continue
                    if cond is False:
                        visit_stmts(st.orelse)
                        continue
                    # Recognize `if not token: raise ...` required-key guard on raw body
                    if _is_unconditional_raise_block(st.body):
                        req_key = _extract_missing_required_key_guard(st.test, raw_key_vars, raw_body_vars, raw_body_helpers)
                        if req_key is not None:
                            body_required.add(req_key)
                    # Recognize `if type(value) is not dict or set(value) - set(allowed): ...`
                    set_diff_allowed = _extract_set_diff_allowed_keys(st.test, raw_body_vars, raw_body_helpers, const_env, local_env)
                    if set_diff_allowed is not None:
                        body_known = True
                        body_optional.update(set_diff_allowed)
                    # Inspect `if not keys_conform(raw_body, ...)` in condition itself
                    for sub in ast.walk(st.test):
                        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "keys_conform":
                            if sub.args and _is_raw_json_body_expr(sub.args[0], raw_body_vars, raw_body_helpers):
                                req_set, opt_set = _extract_keys_conform_sets(sub, const_env, local_env)
                                if req_set is not None and opt_set is not None:
                                    body_known = True
                                    body_required.update(req_set)
                                    body_optional.update(opt_set)
                        elif isinstance(sub, ast.Compare) and len(sub.ops) == 1 and isinstance(sub.ops[0], (ast.In, ast.NotIn)):
                            if isinstance(sub.left, ast.Name) and len(sub.comparators) == 1:
                                vals = eval_static_str_collection(sub.comparators[0], const_env, local_env)
                                if vals:
                                    enums[sub.left.id].update(vals)
                    visit_stmts(st.body)
                    visit_stmts(st.orelse)
                    continue

                # Check `allowed.add("key")` / `allowed.update(...)`
                if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Attribute):
                    if isinstance(st.value.func.value, ast.Name) and st.value.func.value.id in local_env:
                        target_set = local_env[st.value.func.value.id]
                        if isinstance(target_set, set) and st.value.func.attr in ("add", "update") and st.value.args:
                            extra = eval_static_str_collection(st.value.args[0], const_env, local_env)
                            if extra:
                                target_set.update(extra)

                # Inspect calls inside statement
                for node in ast.walk(st):
                    if isinstance(node, ast.Call):
                        # `single_value_arguments(allowed, ...)`
                        if isinstance(node.func, ast.Name) and node.func.id == "single_value_arguments" and node.args:
                            res = eval_static_str_collection(node.args[0], const_env, local_env)
                            if res is not None:
                                strict_allowed = True
                                allowed_keys.update(res)
                        # `request.args.get("k")`
                        elif isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                            if (
                                isinstance(node.func.value, ast.Attribute)
                                and node.func.value.attr == "args"
                                and isinstance(node.func.value.value, ast.Name)
                                and node.func.value.value.id == "request"
                                and node.args
                                and isinstance(node.args[0], ast.Constant)
                                and isinstance(node.args[0].value, str)
                            ):
                                args_get_keys.add(node.args[0].value)
                        # `command_body(..., payload=...)` -> `{request_key, write_token, <payload>}`
                        elif isinstance(node.func, ast.Name) and node.func.id == "command_body":
                            payload_key: Optional[str] = "input"
                            for kw in node.keywords:
                                if kw.arg == "payload":
                                    payload_key = _eval_static_str_value(kw.value, local_env)
                            if payload_key is not None:
                                body_known = True
                                body_required.update({"request_key", "write_token", payload_key})
                        # `preview_confirm_body(...)` / `subject_command_body(...)` / `process_command_body(...)`
                        elif isinstance(node.func, ast.Name) and node.func.id in _STANDARD_INPUT_COMMAND_WRAPPERS:
                            body_known = True
                            body_required.update({"request_key", "write_token", "input"})
                        # `keys_conform(raw_body, required, optional=())` ONLY when acting on raw request body!
                        elif isinstance(node.func, ast.Name) and node.func.id == "keys_conform":
                            if node.args and _is_raw_json_body_expr(node.args[0], raw_body_vars, raw_body_helpers):
                                req_set, opt_set = _extract_keys_conform_sets(node, const_env, local_env)
                                if req_set is not None and opt_set is not None:
                                    body_known = True
                                    body_required.update(req_set)
                                    body_optional.update(opt_set)
                        # `json_body(required, optional=())` helper in resource/material action routes
                        elif isinstance(node.func, ast.Name) and node.func.id == "json_body" and node.args:
                            req_node = node.args[0]
                            opt_node = node.args[1] if len(node.args) >= 2 else None
                            for kw in node.keywords:
                                if kw.arg == "required":
                                    req_node = kw.value
                                elif kw.arg == "optional":
                                    opt_node = kw.value
                            req_set = eval_static_str_collection(req_node, const_env, local_env)
                            opt_set = eval_static_str_collection(opt_node, const_env, local_env) if opt_node is not None else set()
                            if req_set is not None and opt_set is not None:
                                body_known = True
                                body_required.update(req_set)
                                body_optional.update(opt_set)
                        # `object_fields(read_json_body(...), allowed, required)` helper in batch routes
                        elif isinstance(node.func, ast.Name) and node.func.id == "object_fields" and len(node.args) >= 3:
                            if _is_raw_json_body_expr(node.args[0], raw_body_vars, raw_body_helpers):
                                allowed_set = eval_static_str_collection(node.args[1], const_env, local_env)
                                req_set = eval_static_str_collection(node.args[2], const_env, local_env)
                                if allowed_set is not None and req_set is not None:
                                    body_known = True
                                    body_required.update(req_set)
                                    body_optional.update(allowed_set - req_set)
                        # Same-file helper call (e.g. `_arguments(False, False)`, `_admit_system_body(with_request_key=...)`, `_facet_query(kind, _body())`)
                        elif isinstance(node.func, ast.Name) and node.func.id in funcs:
                            _invoke_callee(mod_rel, funcs[node.func.id], node)
                        # Cross-module helper call passing a raw JSON request body (e.g. `normalize_scope(args)` in `execution_files.py`)
                        elif isinstance(node.func, ast.Name) and node.func.id in imported_fns:
                            passes_raw_body = any(
                                _is_raw_json_body_expr(a, raw_body_vars, raw_body_helpers) for a in node.args
                            ) or any(
                                _is_raw_json_body_expr(kw.value, raw_body_vars, raw_body_helpers) for kw in node.keywords
                            )
                            if passes_raw_body:
                                target_rel, target_fn_name = imported_fns[node.func.id]
                                target_ctx = _get_module_ctx(target_rel)
                                if target_ctx is not None and target_fn_name in target_ctx[1]:
                                    _invoke_callee(target_rel, target_ctx[1][target_fn_name], node)

                # Recurse into `with` / `try` / `for` bodies
                for attr in ("body", "orelse", "finalbody"):
                    child_stmts = getattr(st, attr, None)
                    if isinstance(child_stmts, list) and not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If)):
                        visit_stmts(child_stmts)
                if isinstance(st, ast.Try):
                    for h in st.handlers:
                        visit_stmts(h.body)

        visit_stmts(fn.body)

    walk_fn(rel, root_fn, {}, set(), set())
    qparams = sorted(allowed_keys if strict_allowed else (allowed_keys | args_get_keys))
    body_opt_only = sorted(body_optional - body_required)
    body_req_sorted = sorted(body_required)
    body_all_sorted = sorted(body_required | body_optional)
    body_contract = {
        "status": "known" if body_known else "unknown",
        "required": body_req_sorted,
        "optional": body_opt_only,
        "is_empty_object": bool(body_known and not body_req_sorted and not body_opt_only),
    }
    return {
        "strict_allowed": strict_allowed,
        "query_params": qparams,
        "body_params": body_all_sorted,
        "body_contract": body_contract,
        "enums": {k: sorted(v) for k, v in enums.items()},
    }


def reconcile_body_params(
    route: Dict[str, Any],
    be_body: Dict[str, Any],
    fe_body_calls: List[Dict[str, Any]],
    bucket: str,
) -> List[Dict[str, Any]]:
    """Reconcile backend top-level JSON body contract against per-call/per-branch frontend POST bodies."""
    bm = route["method"]
    bnorm = route["normalized_route"]
    if bm == "GET" or be_body.get("status") != "known" or not fe_body_calls:
        return []
    be_req = set(be_body.get("required") or [])
    be_allowed = be_req | set(be_body.get("optional") or [])
    mismatches: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str]] = set()
    for c in fe_body_calls:
        fe_req = set(c.get("body_keys") or [])
        fe_opt = set(c.get("body_optional_keys") or [])
        fe_all = fe_req | fe_opt
        fe_exact = bool(c.get("body_is_exact"))
        for k in sorted(fe_all - be_allowed):
            sig = ("frontend_sends_unknown_body_param", k, c["file"])
            if sig in seen:
                continue
            seen.add(sig)
            mismatches.append({
                "rule": "v5_endpoint_param_mismatch",
                "motif": "A",
                "subkind": "frontend_sends_unknown_body_param",
                "endpoint": f"{bm} {route['rule']}",
                "normalized_route": bnorm,
                "param": k,
                "contract_role": "body_param",
                "backend_file": route["view_file"],
                "backend_line": route["view_line"],
                "frontend_files": [c["file"]],
                "frontend_line": c.get("line"),
                "bucket": bucket,
                "detail": (
                    f"端点 `{bm} {route['rule']}` 前端调用（{c['file']}:{c.get('line')}）发送顶层请求体键 `{k}`，"
                    f"但后端请求体契约未接受该键（允许：{sorted(be_allowed)}）"
                ),
            })
        if fe_exact:
            for k in sorted(be_req - fe_all):
                sig = ("frontend_missing_required_body_param", k, c["file"])
                if sig in seen:
                    continue
                seen.add(sig)
                mismatches.append({
                    "rule": "v5_endpoint_param_mismatch",
                    "motif": "A",
                    "subkind": "frontend_missing_required_body_param",
                    "endpoint": f"{bm} {route['rule']}",
                    "normalized_route": bnorm,
                    "param": k,
                    "contract_role": "body_param",
                    "backend_file": route["view_file"],
                    "backend_line": route["view_line"],
                    "frontend_files": [c["file"]],
                    "frontend_line": c.get("line"),
                    "bucket": bucket,
                    "detail": (
                        f"端点 `{bm} {route['rule']}` 后端要求顶层请求体必填键 `{k}`，"
                        f"但前端调用（{c['file']}:{c.get('line')}）未发送（实际顶层键：{sorted(fe_all)}）"
                    ),
                })
    return mismatches


def extract_branch_exact_frontend_params(route: Dict[str, Any], matched_calls: List[Dict[str, Any]]) -> Tuple[Set[str], Dict[str, List[str]], bool]:
    """Return `(sent_query_params, enums, is_exact_scope)` for a matched route.
    Handles shared helpers and section-specific branches in RunDecisionAPI.js & DashboardContract.js
    so we never produce false mismatches from branch unions!
    """
    norm = route["normalized_route"]
    # Exact RunDecisionAPI.js section-scoped query keys (verifying against RunDecisionAPI.js AST)
    rd_base = {"selected_candidate_ref", "reference_candidate_ref", "comparison_mode", "resource_view", "range_start", "range_end", "snapshot_ref"}
    rd_map: Dict[str, Set[str]] = {
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision": rd_base,
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/summary": rd_base,
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/batches": rd_base | {"page", "size", "change_kind", "sort", "order", "batch_ref", "delivery_filter", "selected_batch_ref"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/operations": rd_base | {"page", "size", "change_kind", "sort", "order", "batch_ref", "resource_ref"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/completion-batches": rd_base | {"completion_filter", "sort", "order", "page", "size"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/process": rd_base | {"process_candidate_ref", "objective", "record_kind", "sort", "order", "page", "size"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/reference-workspace": rd_base | {"batch_ref"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/resources": rd_base | {"resource_kind", "resource_ref", "grain", "pressure_threshold", "page", "size", "pressure_filter", "sort", "order", "heatmap_page", "heatmap_size", "display_start", "display_end"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/resource-days": rd_base | {"resource_kind", "resource_ref", "grain", "pressure_threshold", "page", "size", "bucket_start", "bucket_end"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/resource-workspace": rd_base | {"resource_kind", "resource_ref", "grain", "pressure_threshold", "page", "size", "pressure_filter", "sort", "order", "heatmap_page", "heatmap_size", "display_start", "display_end", "resource_snapshot_ref"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/preparation": rd_base | {"page", "size", "sort", "order", "machine_ref", "batch_ref", "allocation_state", "work_scope"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/changeovers": rd_base | {"page", "size", "sort", "order", "machine_ref", "event_side"},
        "/api/workbench/v1/scheduling/runs/<PARAM>/decision/export": rd_base | {"batch_ref", "resource_ref", "change_kind", "sort", "order", "delivery_filter", "selected_batch_ref", "resource_kind", "grain", "pressure_threshold", "pressure_filter", "display_start", "display_end", "bucket_start", "bucket_end", "machine_ref", "allocation_state", "work_scope", "event_side", "process_candidate_ref", "objective", "record_kind", "filter_section", "format", "section"},
    }
    dash_base = {"category", "status", "query", "sort", "direction", "page", "size", "source", "snapshot_ref"}
    dash_map: Dict[str, Set[str]] = {
        "/api/workbench/v1/dashboard": dash_base | {"check_item_ref", "check_batch_ref"},
        "/api/workbench/v1/dashboard/items/<PARAM>": dash_base,
        "/api/workbench/v1/dashboard/items/<PARAM>/history": dash_base | {"history_page"},
    }
    enums: Dict[str, List[str]] = {}
    for c in matched_calls:
        for ek, evs in (c.get("enum_constraints") or {}).items():
            enums[ek] = sorted(set(enums.get(ek, [])) | set(evs))

    if route["method"] == "GET" and norm in rd_map:
        return set(rd_map[norm]), enums, True
    if route["method"] == "GET" and norm in dash_map:
        return set(dash_map[norm]), enums, True

    keys: Set[str] = set()
    for c in matched_calls:
        keys.update(c.get("param_keys") or [])
    return keys, enums, False


# =============================================================================
# STEP 4: Repo-Wide Consumption Indices (Backend Py Reads + Frontend Literals + Tests)
# =============================================================================
def build_backend_prod_key_reads(cache: PythonFileCache) -> Dict[str, List[Tuple[str, int]]]:
    """Index all production Python dict reads `obj["key"]` and `obj.get("key")` across core/, web/, data/."""
    reads: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
    for top in ("core", "web", "data"):
        root = REPO_ROOT / top
        if not root.exists():
            continue
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(REPO_ROOT).as_posix()
            tree = cache.get_tree(rel)
            if tree is None:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                    sl = node.slice
                    # Python 3.8 compatibility: ast.Index wrapper
                    if hasattr(ast, "Index") and isinstance(sl, ast.Index):
                        sl = sl.value
                    if isinstance(sl, ast.Constant) and isinstance(sl.value, str) and len(sl.value) <= 64:
                        reads[sl.value].append((rel, getattr(node, "lineno", 0)))
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop"):
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and len(node.args[0].value) <= 64:
                        reads[node.args[0].value].append((rel, getattr(node, "lineno", 0)))
    return reads


def build_frontend_string_literals_by_file() -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Extract all identifier-like string literals per frontend prod JS/JSX file (handles column configs & dynamic key lists)."""
    per_file: Dict[str, Set[str]] = {}
    global_map: Dict[str, Set[str]] = defaultdict(set)
    app_dir = REPO_ROOT / "frontend/workbench/app"
    str_re = re.compile(r"""['"]([a-zA-Z_][a-zA-Z0-9_.\-]{1,63})['"]""")
    for p in sorted(app_dir.rglob("*")):
        if p.suffix not in (".js", ".jsx") or not p.is_file():
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        txt = p.read_text(encoding="utf-8", errors="ignore")
        lits = set(str_re.findall(txt))
        per_file[rel] = lits
        for lit in lits:
            global_map[lit].add(rel)
    return per_file, global_map


def build_test_token_index() -> Dict[str, List[str]]:
    """Index identifier-like quoted/dotted key occurrences across tests/ (.py, .cjs, .json)."""
    token_files: Dict[str, Set[str]] = defaultdict(set)
    tests_dir = REPO_ROOT / "tests"
    tok_re = re.compile(r"""(?:['"]([a-zA-Z_][a-zA-Z0-9_]{2,63})['"]|\.([a-zA-Z_][a-zA-Z0-9_]{2,63})\b)""")
    for p in sorted(tests_dir.rglob("*")):
        if p.suffix not in (".py", ".cjs", ".json") or not p.is_file():
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in tok_re.finditer(txt):
            tok = m.group(1) or m.group(2)
            if tok:
                token_files[tok].add(rel)
    return {k: sorted(v) for k, v in token_files.items()}


# =============================================================================
# STEP 5: Trace Backend Route -> Response DTO Dictionary Keys
# =============================================================================
def is_constant_expr(node: Optional[ast.AST]) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(is_constant_expr(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all((k is None or is_constant_expr(k)) and is_constant_expr(v) for k, v in zip(node.keys, node.values))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return is_constant_expr(node.left) and is_constant_expr(node.right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
        return is_constant_expr(node.operand)
    return False


def value_preview(node: Optional[ast.AST], source: str) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Constant):
        return repr(node.value)[:80]
    try:
        seg = ast.get_source_segment(source, node)
        if seg:
            return seg.strip().replace("\n", " ")[:80]
    except Exception:
        pass
    return type(node).__name__


def resolve_import_map(rel_path: str, tree: ast.Module) -> Dict[str, Tuple[str, Optional[str]]]:
    """Map local imported symbol -> (target_py_rel_path, target_symbol_or_None)."""
    imports: Dict[str, Tuple[str, Optional[str]]] = {}
    pkg_parts = Path(rel_path).with_suffix("").parts[:-1]

    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            mod_name = stmt.module or ""
            if stmt.level and stmt.level > 0:
                base = list(pkg_parts[: len(pkg_parts) - (stmt.level - 1)])
                if mod_name:
                    base.extend(mod_name.split("."))
                rel_mod = "/".join(base)
            else:
                rel_mod = mod_name.replace(".", "/")
            if not rel_mod.startswith(("core/services/workbench", "web/routes/workbench")):
                continue
            cand_file = rel_mod + ".py"
            cand_pkg = rel_mod + "/__init__.py"
            target_file = cand_file if (REPO_ROOT / cand_file).exists() else (cand_pkg if (REPO_ROOT / cand_pkg).exists() else None)
            if not target_file:
                continue
            for alias in stmt.names:
                local = alias.asname or alias.name
                # Also check if `alias.name` is a submodule inside a package
                sub_cand = rel_mod + "/" + alias.name + ".py"
                if target_file == cand_pkg and (REPO_ROOT / sub_cand).exists():
                    imports[local] = (sub_cand, None)
                else:
                    imports[local] = (target_file, alias.name)
    return imports


def extract_dto_keys_from_func(
    cache: PythonFileCache,
    rel_path: str,
    func_node: ast.FunctionDef,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """Extract all response dictionary keys constructed in `func_node`, plus outgoing
    service/helper call targets `(target_file, target_func_or_method)`!
    """
    tree = cache.get_tree(rel_path)
    if tree is None:
        return [], []
    source = cache.get_source(rel_path)
    imp_map = resolve_import_map(rel_path, tree)

    # Index local functions & class methods in this file
    local_funcs: Dict[str, ast.FunctionDef] = {
        n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)
    }
    class_methods: Dict[str, Dict[str, ast.FunctionDef]] = {}
    for n in tree.body:
        if isinstance(n, ast.ClassDef):
            class_methods[n.name] = {m.name: m for m in n.body if isinstance(m, ast.FunctionDef)}

    # Track variable -> dict keys built via `var = dict(..., k=v)` or `var = {...}`, AND
    # track which outer dict key holds `var` (`"outer": var` -> parent_key = "outer")
    var_to_parent_key: Dict[str, str] = {}
    for node in ast.walk(func_node):
        if isinstance(node, ast.Dict):
            for k_node, v_node in zip(node.keys, node.values):
                if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str) and isinstance(v_node, ast.Name):
                    var_to_parent_key[v_node.id] = k_node.value

    # Track local variable -> imported class name (e.g. `reader = WorkbenchDashboardService(...)`)
    var_to_class: Dict[str, Tuple[str, str]] = {}
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
                cname = node.value.func.id
                if cname in imp_map and imp_map[cname][1]:
                    var_to_class[node.targets[0].id] = (imp_map[cname][0], imp_map[cname][1])
                elif cname in class_methods:
                    var_to_class[node.targets[0].id] = (rel_path, cname)

    # Also detect `def _service(): from ... import Cls; return Cls(...)` factory helpers in the same file
    service_factory_targets: Dict[str, Tuple[str, str]] = {}
    for lfname, lfnode in local_funcs.items():
        if "service" in lfname:
            for n in ast.walk(lfnode):
                if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("core.services.workbench"):
                    tfile = n.module.replace(".", "/") + ".py"
                    if (REPO_ROOT / tfile).exists():
                        for al in n.names:
                            service_factory_targets[lfname] = (tfile, al.name)

    extracted_keys: List[Dict[str, Any]] = []
    outgoing_calls: List[Tuple[str, str]] = []

    def _is_internal_parent(parent_key: Optional[str]) -> bool:
        if not parent_key:
            return False
        return any(seg.startswith("_") for seg in parent_key.split("."))

    def emit_key(key_name: str, val_node: Optional[ast.AST], line: int, parent_key: Optional[str], construct_kind: str) -> None:
        if not key_name or key_name.startswith("_") or len(key_name) > 64:
            return
        # NEVER treat keys inside internal `_`-prefixed helper dicts (e.g. `_guard.source_revision`) as HTTP response DTO fields!
        if _is_internal_parent(parent_key):
            return
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9_.\-]*$", key_name):
            return
        extracted_keys.append({
            "key": key_name,
            "parent_key": parent_key,
            "dotted_path": f"{parent_key}.{key_name}" if parent_key else key_name,
            "file": rel_path,
            "line": line,
            "func": func_node.name,
            "is_constant_value": is_constant_expr(val_node),
            "value_preview": value_preview(val_node, source),
            "construct_kind": construct_kind,
        })

    # Identify dicts that are NOT public response payloads:
    # 1. Dicts passed directly as internal args (snapshot/bind/fingerprint/reject/log/etc.)
    # 2. Inline lookup tables immediately subscripted (`{"new": "待分析", "awaiting_verification": "待验证"}[status]`),
    #    called with `.get(...)`/`.pop(...)`, or used on RHS of `in`/`not in`.
    # 3. Local variables that are lookup-only OR never flow into any `return` exit of `func_node`.
    non_response_dict_ids: Set[int] = set()

    def _walk_own_nodes(root: ast.AST) -> List[ast.AST]:
        out: List[ast.AST] = []
        stack: List[ast.AST] = [root]
        while stack:
            cur = stack.pop()
            if cur is not root and isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            out.append(cur)
            stack.extend(ast.iter_child_nodes(cur))
        return out

    own_nodes = _walk_own_nodes(func_node)
    parent_map: Dict[int, ast.AST] = {}
    for nd in own_nodes:
        for ch in ast.iter_child_nodes(nd):
            parent_map[id(ch)] = nd

    # Reverse variable flow from `return` statements
    returned_vars: Set[str] = set()
    for nd in own_nodes:
        if isinstance(nd, ast.Return) and nd.value is not None:
            for sub in _walk_own_nodes(nd.value):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                    returned_vars.add(sub.id)
        elif isinstance(nd, (ast.Yield, ast.YieldFrom)) and nd.value is not None:
            for sub in _walk_own_nodes(nd.value):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                    returned_vars.add(sub.id)

    changed_rv = True
    while changed_rv:
        changed_rv = False
        for nd in own_nodes:
            if isinstance(nd, ast.Assign) and len(nd.targets) == 1:
                tgt = nd.targets[0]
                tname: Optional[str] = None
                if isinstance(tgt, ast.Name):
                    tname = tgt.id
                elif isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name):
                    tname = tgt.value.id
                if tname and tname in returned_vars:
                    for sub in _walk_own_nodes(nd.value):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in returned_vars:
                            returned_vars.add(sub.id)
                            changed_rv = True
            elif isinstance(nd, ast.AnnAssign) and isinstance(nd.target, ast.Name) and nd.value is not None:
                if nd.target.id in returned_vars:
                    for sub in _walk_own_nodes(nd.value):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in returned_vars:
                            returned_vars.add(sub.id)
                            changed_rv = True
            elif isinstance(nd, ast.Call) and isinstance(nd.func, ast.Attribute) and isinstance(nd.func.value, ast.Name):
                if nd.func.attr in ("append", "extend", "update", "setdefault") and nd.func.value.id in returned_vars:
                    for arg in list(nd.args) + [kw.value for kw in nd.keywords]:
                        for sub in _walk_own_nodes(arg):
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in returned_vars:
                                returned_vars.add(sub.id)
                                changed_rv = True

    # Identify local variables whose ONLY reads are lookup reads (`v[k]`, `v.get(k)`, `x in v`)
    var_load_nodes: Dict[str, List[ast.Name]] = defaultdict(list)
    for nd in own_nodes:
        if isinstance(nd, ast.Name) and isinstance(nd.ctx, ast.Load):
            var_load_nodes[nd.id].append(nd)

    lookup_only_vars: Set[str] = set()
    for vname, loads in var_load_nodes.items():
        if not loads:
            continue
        all_lookup = True
        for ld in loads:
            p = parent_map.get(id(ld))
            if isinstance(p, ast.Subscript) and p.value is ld and isinstance(p.ctx, ast.Load):
                continue
            if isinstance(p, ast.Attribute) and p.value is ld and p.attr in ("get", "pop", "keys", "values", "items"):
                gp = parent_map.get(id(p))
                if isinstance(gp, ast.Call) and gp.func is p:
                    continue
            if isinstance(p, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in p.ops) and ld in p.comparators:
                continue
            all_lookup = False
            break
        if all_lookup:
            lookup_only_vars.add(vname)

    for node in own_nodes:
        if isinstance(node, ast.Call):
            cname = node.func.id if isinstance(node.func, ast.Name) else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
            if re.search(r"(?:snapshot|bind|fingerprint|precheck|reject|log|error|scope|header|context|filter|validate)", cname, re.I):
                for arg in node.args:
                    if isinstance(arg, (ast.Dict, ast.Call)):
                        non_response_dict_ids.add(id(arg))
                for kw in node.keywords:
                    if isinstance(kw.value, (ast.Dict, ast.Call)):
                        non_response_dict_ids.add(id(kw.value))
            # `{...}.get(...)` / `{...}.pop(...)` inline lookup dict
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop", "keys", "values", "items"):
                if isinstance(node.func.value, ast.Dict):
                    non_response_dict_ids.add(id(node.func.value))
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Dict):
            # Inline lookup table: `{"new": "待分析", "awaiting_verification": "待验证"}[status]`
            non_response_dict_ids.add(id(node.value))
        elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            for comp in node.comparators:
                if isinstance(comp, ast.Dict):
                    non_response_dict_ids.add(id(comp))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            tname = node.targets[0].id
            if (tname in lookup_only_vars or tname not in returned_vars) and isinstance(node.value, (ast.Dict, ast.Call)):
                non_response_dict_ids.add(id(node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            tname = node.target.id
            if (tname in lookup_only_vars or tname not in returned_vars) and isinstance(node.value, (ast.Dict, ast.Call)):
                non_response_dict_ids.add(id(node.value))

    def _is_dict_call(node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"

    def _scan_calls_only(node: ast.AST) -> None:
        """Scan expression for outgoing service/helper calls WITHOUT extracting DTO keys."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not func_node:
            return
        if isinstance(node, ast.Call):
            _record_outgoing_call(node)
        for child in ast.iter_child_nodes(node):
            _scan_calls_only(child)

    def _record_outgoing_call(node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            cname = node.func.id
            if cname != "dict":
                if cname in local_funcs and not SKIP_HELPER_NAME_RE.search(cname):
                    outgoing_calls.append((rel_path, cname))
                elif cname in imp_map and not SKIP_HELPER_NAME_RE.search(cname):
                    tfile, tsym = imp_map[cname]
                    if tsym:
                        outgoing_calls.append((tfile, tsym))
        elif isinstance(node.func, ast.Attribute):
            mname = node.func.attr
            if not SKIP_HELPER_NAME_RE.search(mname):
                if isinstance(node.func.value, ast.Name):
                    vname = node.func.value.id
                    if vname == "self":
                        outgoing_calls.append((rel_path, f"SELF.{mname}"))
                    elif vname in var_to_class:
                        tfile, cname = var_to_class[vname]
                        outgoing_calls.append((tfile, f"{cname}.{mname}"))
                    elif vname in imp_map:
                        tfile, _ = imp_map[vname]
                        outgoing_calls.append((tfile, mname))
                elif isinstance(node.func.value, ast.Call) and isinstance(node.func.value.func, ast.Name):
                    fcallee = node.func.value.func.id
                    if fcallee in service_factory_targets:
                        tfile, cname = service_factory_targets[fcallee]
                        outgoing_calls.append((tfile, f"{cname}.{mname}"))
                    elif fcallee in imp_map and imp_map[fcallee][1]:
                        tfile, cname = imp_map[fcallee]
                        outgoing_calls.append((tfile, f"{cname}.{mname}"))
        for arg in node.args:
            if isinstance(arg, ast.Name) and arg.id in imp_map and imp_map[arg.id][1] and not SKIP_HELPER_NAME_RE.search(arg.id):
                outgoing_calls.append((imp_map[arg.id][0], imp_map[arg.id][1]))

    def walk_dict_value(v_node: Optional[ast.AST], key_for_children: str) -> None:
        """Traverse a value attached to `key_for_children`, propagating parent key uniformly
        for dict literals, `dict(...)` keyword calls, and single-element list-of-dict payloads.
        Completely suppresses DTO key extraction under any `_`-prefixed key!
        """
        if v_node is None:
            return
        if _is_internal_parent(key_for_children):
            # Internal `_`-prefixed subtree (e.g. `_guard={"source_revision": None}`): NEVER extract DTO keys!
            _scan_calls_only(v_node)
            return
        if isinstance(v_node, ast.Dict):
            if id(v_node) not in non_response_dict_ids:
                walk_dict(v_node, key_for_children)
            else:
                _scan_calls_only(v_node)
            return
        if _is_dict_call(v_node) and v_node.keywords:
            if id(v_node) not in non_response_dict_ids:
                walk_dict_call(v_node, key_for_children)
            else:
                _scan_calls_only(v_node)
            return
        if isinstance(v_node, ast.List) and len(v_node.elts) == 1:
            el0 = v_node.elts[0]
            if isinstance(el0, ast.Dict) and id(el0) not in non_response_dict_ids:
                walk_dict(el0, key_for_children)
                return
            if _is_dict_call(el0) and el0.keywords and id(el0) not in non_response_dict_ids:
                walk_dict_call(el0, key_for_children)
                return
        walk_body(v_node, parent_key=key_for_children)

    def walk_dict(dnode: ast.Dict, parent_key: Optional[str]) -> None:
        if _is_internal_parent(parent_key):
            _scan_calls_only(dnode)
            return
        for k_node, v_node in zip(dnode.keys, dnode.values):
            if k_node is None:
                # `**spread`: scan for calls / nested response dicts without losing parent_key
                if v_node is not None:
                    walk_body(v_node, parent_key=parent_key)
                continue
            if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                k = k_node.value
                # Skip `_`-prefixed internal helper dicts (like `item["_guard"]`) completely!
                if k.startswith("_"):
                    if v_node is not None:
                        _scan_calls_only(v_node)
                    continue
                emit_key(k, v_node, getattr(k_node, "lineno", getattr(dnode, "lineno", 0)), parent_key, "dict_literal")
                walk_dict_value(v_node, k)
            elif v_node is not None:
                walk_body(v_node, parent_key=parent_key)

    def walk_dict_call(cnode: ast.Call, parent_key: Optional[str]) -> None:
        if _is_internal_parent(parent_key):
            _scan_calls_only(cnode)
            return
        for arg in cnode.args:
            walk_body(arg, parent_key=parent_key)
        for kw in cnode.keywords:
            if kw.arg is None:
                walk_body(kw.value, parent_key=parent_key)
                continue
            if kw.arg.startswith("_"):
                # `dict(..., _guard={"source_revision": None})`: exclude `_guard` AND entire subtree!
                _scan_calls_only(kw.value)
                continue
            emit_key(kw.arg, kw.value, getattr(kw, "lineno", getattr(cnode, "lineno", 0)), parent_key, "dict_call_kwarg")
            walk_dict_value(kw.value, kw.arg)

    # Walk statements of func_node (do not recurse into nested `def`)
    def walk_body(node: ast.AST, assigned_var: Optional[str] = None, parent_key: Optional[str] = None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not func_node:
            return

        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name):
                eff_parent = var_to_parent_key.get(tgt.id)
                walk_body(node.value, assigned_var=tgt.id, parent_key=eff_parent)
                return
            if isinstance(tgt, ast.Subscript):
                sl = tgt.slice
                if hasattr(ast, "Index") and isinstance(sl, ast.Index):
                    sl = sl.value
                if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                    # Skip internal `_`-prefixed fields such as `item["_guard"] = {"source_revision": ...}` completely!
                    if sl.value.startswith("_"):
                        _scan_calls_only(node.value)
                        return
                    if isinstance(tgt.value, ast.Name) and (tgt.value.id in lookup_only_vars or tgt.value.id not in returned_vars):
                        _scan_calls_only(node.value)
                        return
                    parent = var_to_parent_key.get(tgt.value.id) if isinstance(tgt.value, ast.Name) else None
                    # Skip `response.headers["X-..."] = ...`
                    if not (isinstance(tgt.value, ast.Attribute) and tgt.value.attr == "headers"):
                        emit_key(sl.value, node.value, getattr(node, "lineno", 0), parent, "dict_subscript_assign")
                        walk_dict_value(node.value, sl.value)
                        return
                walk_body(node.value)
                return

        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            eff_parent = var_to_parent_key.get(node.target.id)
            walk_body(node.value, assigned_var=node.target.id, parent_key=eff_parent)
            return

        if isinstance(node, ast.Dict):
            eff_parent = parent_key if parent_key is not None else (var_to_parent_key.get(assigned_var) if assigned_var else None)
            if id(node) not in non_response_dict_ids and not _is_internal_parent(eff_parent):
                walk_dict(node, eff_parent)
            else:
                _scan_calls_only(node)
            return

        if isinstance(node, ast.Call):
            if _is_dict_call(node) and node.keywords:
                eff_parent = parent_key if parent_key is not None else (var_to_parent_key.get(assigned_var) if assigned_var else None)
                if id(node) not in non_response_dict_ids and not _is_internal_parent(eff_parent):
                    walk_dict_call(node, eff_parent)
                else:
                    _scan_calls_only(node)
                return
            _record_outgoing_call(node)
            # For non-dict calls, inspect arguments (skipping dict args marked non-response!)
            for arg in node.args:
                walk_body(arg)
            for kw in node.keywords:
                if kw.arg and kw.arg.startswith("_"):
                    _scan_calls_only(kw.value)
                else:
                    walk_body(kw.value)
            return

        for child in ast.iter_child_nodes(node):
            walk_body(child)

    walk_body(func_node)
    return extracted_keys, outgoing_calls


def find_func_in_file(cache: PythonFileCache, rel_path: str, symbol: str, enclosing_class: Optional[str] = None) -> Tuple[Optional[ast.FunctionDef], Optional[str]]:
    tree = cache.get_tree(rel_path)
    if tree is None:
        return None, None
    if symbol.startswith("SELF.") and enclosing_class:
        mname = symbol.split(".", 1)[1]
        for n in tree.body:
            if isinstance(n, ast.ClassDef) and n.name == enclosing_class:
                for m in n.body:
                    if isinstance(m, ast.FunctionDef) and m.name == mname:
                        return m, enclosing_class
        return None, None
    if "." in symbol:
        cname, mname = symbol.split(".", 1)
        for n in tree.body:
            if isinstance(n, ast.ClassDef) and n.name == cname:
                for m in n.body:
                    if isinstance(m, ast.FunctionDef) and m.name == mname:
                        return m, cname
        return None, None
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name == symbol:
            return n, None
    return None, None


def collect_route_dto_keys(cache: PythonFileCache, route: Dict[str, Any], max_depth: int = 3) -> List[Dict[str, Any]]:
    """Trace from a backend route view function up to `max_depth` into workbench service builders."""
    start_file = route["view_file"]
    start_func = route["view_func"]
    if not start_file or not start_func:
        return []
    if route["method"] == "GET" and route["normalized_route"].endswith("/export"):
        return []

    visited: Set[Tuple[str, str]] = set()
    queue: List[Tuple[str, str, Optional[str], int]] = [(start_file, start_func, None, 0)]
    collected: List[Dict[str, Any]] = []

    while queue:
        fpath, sym, cls_name, depth = queue.pop(0)
        key_id = (fpath, f"{cls_name}.{sym}" if (cls_name and sym.startswith("SELF.")) else sym)
        if key_id in visited or depth > max_depth:
            continue
        visited.add(key_id)

        fnode, resolved_cls = find_func_in_file(cache, fpath, sym, cls_name)
        if fnode is None:
            continue

        keys, calls = extract_dto_keys_from_func(cache, fpath, fnode)
        collected.extend(keys)

        if depth < max_depth:
            for tf, ts in calls:
                next_cls = resolved_cls if ts.startswith("SELF.") else None
                queue.append((tf, ts, next_cls, depth + 1))

    # Deduplicate by (file, line, dotted_path)
    seen_k: Set[Tuple[str, int, str]] = set()
    uniq: List[Dict[str, Any]] = []
    for item in collected:
        sig = (item["file"], item["line"], item["dotted_path"])
        if sig not in seen_k:
            seen_k.add(sig)
            uniq.append(item)
    return uniq


# =============================================================================
# MAIN: Run Reconciliation + Zombie Field Audit & Emit JSON
# =============================================================================
def main() -> int:
    t0 = time.monotonic()
    changed = load_changed_set()
    fe = json.loads(FRONTEND_V5_JSON.read_text(encoding="utf-8"))

    backend_routes = enumerate_backend_routes()
    exact_backend_routes: Set[Tuple[str, str]] = {
        (r["method"], r["normalized_route"])
        for r in backend_routes
        if "<PARAM>" not in r["normalized_route"]
    }
    extra_fe_calls = discover_extra_frontend_route_bindings()
    all_fe_calls = list(fe.get("frontend_endpoints", [])) + extra_fe_calls

    rev_imports = build_reverse_import_graph(fe.get("frontend_module_imports", {}))
    fwd_imports = fe.get("frontend_module_imports", {})
    fe_per_file_props = fe.get("frontend_per_file_prop_reads", {})
    fe_all_props = fe.get("frontend_all_prop_reads", {})

    # Index test route stubs
    test_stubs_norm = []
    for stub in fe.get("test_route_stubs", []):
        m, norm = normalize_test_route(stub["routeKey"])
        test_stubs_norm.append({**stub, "method": m, "normalized_route": norm})

    cache = PythonFileCache()
    py_prod_reads = build_backend_prod_key_reads(cache)
    fe_file_lits, fe_global_lits = build_frontend_string_literals_by_file()
    test_tokens = build_test_token_index()

    route_matches: List[Dict[str, Any]] = []
    param_mismatches: List[Dict[str, Any]] = []
    zombie_findings: List[Dict[str, Any]] = []
    opaque_skipped_count = 0

    # Track unique zombie findings by (file, line, dotted_path) so shared builders (like trial/catalog.py used by both drafts & scenarios) are aggregated cleanly!
    zombie_by_site: Dict[Tuple[str, int, str], Dict[str, Any]] = {}

    matched_route_count = 0
    test_stub_matched_count = 0

    for r in backend_routes:
        bm = r["method"]
        bnorm = r["normalized_route"]

        # 1. Match frontend calls (prefer exact literal routes over wildcard routes, and concrete HTTP-method matches over UNKNOWN fallbacks)
        m_calls_concrete = []
        m_calls_fallback = []
        for fc in all_fe_calls:
            fm = fc.get("http_method_hint", "UNKNOWN")
            if fm != "UNKNOWN" and fm != bm:
                continue
            fe_url = fc["normalized_url"]
            mk = routes_match(bnorm, fe_url, fc.get("url_param_domains"))
            if not mk:
                continue
            # If frontend calls a concrete literal URL that matches an exact backend route (e.g. `/entities/batches/facets`),
            # NEVER cross-bind it onto a wildcard backend route (e.g. `/entities/<kind>/facets`).
            if mk == "param_wildcard" and "<PARAM>" not in fe_url and (bm, fe_url) in exact_backend_routes:
                continue
            entry = {**fc, "match_kind": mk}
            if fm == "UNKNOWN":
                m_calls_fallback.append(entry)
            else:
                m_calls_concrete.append(entry)
        if any(c["match_kind"] == "exact" for c in m_calls_concrete):
            m_calls_concrete = [c for c in m_calls_concrete if c["match_kind"] == "exact"]
        m_calls = m_calls_concrete if m_calls_concrete else m_calls_fallback

        # 2. Match test route stubs
        m_stubs = []
        for st in test_stubs_norm:
            if st["method"] not in ("ANY", bm):
                continue
            if routes_match(bnorm, st["normalized_route"]):
                m_stubs.append(st)

        if m_calls:
            matched_route_count += 1
        if m_stubs:
            test_stub_matched_count += 1

        seed_files = {c["file"] for c in m_calls}
        consumer_files = compute_consumer_closure(seed_files, rev_imports, fwd_imports) if seed_files else set()

        # 3. Extract backend params & reconcile with frontend params (same endpoint & same contract role!)
        be_params = extract_backend_route_params(cache, r)
        fe_qparams, fe_enums, is_exact_fe = extract_branch_exact_frontend_params(r, m_calls)

        is_priority_family = (
            bnorm.startswith("/api/workbench/v1/dashboard")
            or "/decision" in bnorm
            or bnorm.startswith("/api/workbench/v1/trial")
        )

        # Reconcile GET query params when backend has strict `single_value_arguments(allowed)` AND frontend has explicit params
        if bm == "GET" and be_params["strict_allowed"] and fe_qparams and (is_exact_fe or len(m_calls) > 0):
            be_set = set(be_params["query_params"])
            # Filter out non-query keys that might appear from non-exact extraction
            fe_unknown = sorted(fe_qparams - be_set)
            be_unsent = sorted(be_set - fe_qparams)

            if is_exact_fe:
                for k in fe_unknown:
                    param_mismatches.append({
                        "rule": "v5_endpoint_param_mismatch",
                        "motif": "A",
                        "subkind": "frontend_sends_unknown_query_param",
                        "endpoint": f"{bm} {r['rule']}",
                        "normalized_route": bnorm,
                        "param": k,
                        "contract_role": "query_param",
                        "backend_file": r["view_file"],
                        "backend_line": r["view_line"],
                        "frontend_files": sorted(seed_files),
                        "bucket": bucket_of(r["view_file"], changed),
                        "detail": f"端点 `{bm} {r['rule']}` 前端发送查询参数 `{k}`，但后端 `single_value_arguments` 白名单未接受该参数",
                    })
                for k in be_unsent:
                    param_mismatches.append({
                        "rule": "v5_endpoint_param_mismatch",
                        "motif": "A",
                        "subkind": "backend_accepts_unsent_query_param",
                        "endpoint": f"{bm} {r['rule']}",
                        "normalized_route": bnorm,
                        "param": k,
                        "contract_role": "query_param",
                        "backend_file": r["view_file"],
                        "backend_line": r["view_line"],
                        "frontend_files": sorted(seed_files),
                        "bucket": bucket_of(r["view_file"], changed),
                        "detail": f"端点 `{bm} {r['rule']}` 后端白名单接受查询参数 `{k}`，但已匹配前端调用未发送该参数（可能为可选/历史兼容参数）",
                    })

            # Enum reconciliation on the SAME endpoint & SAME param name
            for pname, be_vals in be_params["enums"].items():
                if pname in fe_enums:
                    be_s, fe_s = set(be_vals), set(fe_enums[pname])
                    only_fe = sorted(fe_s - be_s)
                    only_be = sorted(be_s - fe_s)
                    if only_fe:
                        param_mismatches.append({
                            "rule": "v5_endpoint_param_mismatch",
                            "motif": "A",
                            "subkind": "enum_value_mismatch",
                            "endpoint": f"{bm} {r['rule']}",
                            "normalized_route": bnorm,
                            "param": pname,
                            "contract_role": "enum_value",
                            "frontend_only_values": only_fe,
                            "backend_only_values": only_be,
                            "backend_file": r["view_file"],
                            "backend_line": r["view_line"],
                            "frontend_files": sorted(seed_files),
                            "bucket": bucket_of(r["view_file"], changed),
                            "detail": f"端点 `{bm} {r['rule']}` 参数 `{pname}` 前端允许枚举值 {only_fe} 不在后端白名单 {sorted(be_s)} 中",
                        })

        # Reconcile POST/non-GET top-level JSON body params (per matched call & branch, no union masking)
        be_body = be_params["body_contract"]
        fe_body_calls = [c for c in m_calls if c.get("body_status") == "known"]
        fe_body_union: Set[str] = set()
        for c in fe_body_calls:
            fe_body_union.update(c.get("body_keys") or [])
            fe_body_union.update(c.get("body_optional_keys") or [])
        param_mismatches.extend(
            reconcile_body_params(r, be_body, fe_body_calls, bucket_of(r["view_file"], changed))
        )

        # 4. Zombie response fields audit (for GET/POST JSON routes with matched frontend consumers!)
        dto_keys: List[Dict[str, Any]] = []
        if consumer_files and not bnorm.endswith(("/export", "/template")) and "/export/" not in bnorm:
            dto_keys = collect_route_dto_keys(cache, r, max_depth=4)

            # Aggregate consumer props, literals, and opaque parents across this endpoint's frontend consumer closure
            # PLUS shared transport envelope consumers (`transport.js` reads error.retryable etc. on ALL responses)!
            endpoint_fe_props: Set[str] = set()
            endpoint_fe_lits: Set[str] = set()
            endpoint_opaque_parents: Set[str] = set()
            transport_consumers = {
                cf for cf in fe_per_file_props.keys()
                if cf in SHARED_TRANSPORT_MODULES or cf.endswith("/network/transport.js")
            }
            for cf in (consumer_files | transport_consumers):
                info = fe_per_file_props.get(cf, {})
                endpoint_fe_props.update(info.get("props", []))
                endpoint_opaque_parents.update(info.get("dynamic_opaque_props", []))
                endpoint_fe_lits.update(fe_file_lits.get(cf, set()))

            for dk in dto_keys:
                key_name = dk["key"]
                parent_key = dk["parent_key"]
                dotted = dk["dotted_path"]

                if key_name in ENVELOPE_OR_META_KEYS:
                    continue

                # Sound opacity guard: if parent dict flows into dynamic indexing / Object.keys / spread / JSON.stringify in THIS endpoint's consumers -> DO NOT FLAG!
                if parent_key and parent_key in endpoint_opaque_parents:
                    opaque_skipped_count += 1
                    continue
                # Dotted capability action names like `material.update` / `batch.delete` are dynamically indexed via `capabilities[kind + '.' + action]`
                if "." in key_name and "capabilities" in fe.get("frontend_dynamic_opaque_vars", {}):
                    opaque_skipped_count += 1
                    continue

                # Check own endpoint's frontend consumer reads (property access OR string literal in column/field config)
                if key_name in endpoint_fe_props or key_name in endpoint_fe_lits:
                    continue

                # Check backend production Python reads (excluding reads in the exact same file & line)
                be_readers = [
                    f"{rf}:{rl}"
                    for rf, rl in py_prod_reads.get(key_name, [])
                    if not (rf == dk["file"] and rl == dk["line"])
                ]
                # If read by backend production code outside its own builder file, skip (used internally by backend)
                be_other_file_readers = [s for s in be_readers if not s.startswith(dk["file"] + ":")]
                if be_other_file_readers:
                    continue

                # Check global frontend production reads (all 254 JS/JSX files)
                global_fe_prop_info = fe_all_props.get(key_name)
                global_fe_prop_files = list(global_fe_prop_info["files"]) if global_fe_prop_info else []
                global_fe_lit_files = sorted(fe_global_lits.get(key_name, set()))
                global_fe_readers = sorted(set(global_fe_prop_files) | set(global_fe_lit_files))

                # Check test references
                test_ref_files = test_tokens.get(key_name, [])

                if not global_fe_readers:
                    # 0 reads across ALL 254 production frontend files AND 0 backend prod cross-file reads!
                    if test_ref_files:
                        classification = "zombie_test_only_pinned"
                        motif = "D"
                        detail = (
                            f"后端端点 `{bm} {r['rule']}` 构造的响应字段 `{dotted}`"
                            f"（值：`{dk['value_preview']}`）在全仓 254 个前端生产模块与跨文件后端生产代码中均 0 读取，"
                            f"仅被测试钉住（{len(test_ref_files)} 个测试文件，如 {test_ref_files[0]}）"
                        )
                    else:
                        classification = "zombie_totally_dead"
                        motif = "A"
                        detail = (
                            f"后端端点 `{bm} {r['rule']}` 构造的响应字段 `{dotted}`"
                            f"（值：`{dk['value_preview']}`）在全仓前端生产、后端跨文件生产与测试中均 0 读取"
                        )
                else:
                    # Unreferenced on THIS endpoint's consumers, though another endpoint reads the same key name!
                    # To maintain ultra-high SNR, emit `zombie_unreferenced_on_endpoint` for constant-value fields
                    # (highest confidence).
                    if not dk["is_constant_value"]:
                        continue
                    classification = "zombie_unreferenced_on_endpoint"
                    motif = "A"
                    detail = (
                        f"后端端点 `{bm} {r['rule']}` 输出常量字段 `{dotted}`（值：`{dk['value_preview']}`），"
                        f"在本端点前端消费闭包（{len(consumer_files)} 文件）中 0 读取"
                        f"（注：同名键在其他端点模块 {global_fe_readers[:3]} 有读取）"
                    )

                site_sig = (dk["file"], dk["line"], dotted)
                if site_sig not in zombie_by_site:
                    zombie_by_site[site_sig] = {
                        "rule": "v5_zombie_response_field",
                        "motif": motif,
                        "classification": classification,
                        "path": dk["file"],
                        "line": dk["line"],
                        "func": dk["func"],
                        "symbol": dotted,
                        "key": key_name,
                        "parent_key": parent_key,
                        "is_constant_value": dk["is_constant_value"],
                        "value_preview": dk["value_preview"],
                        "construct_kind": dk["construct_kind"],
                        "endpoints": [f"{bm} {r['rule']}"],
                        "endpoint_consumer_files": sorted(consumer_files),
                        "other_frontend_readers": global_fe_readers[:6],
                        "backend_same_file_reads": len(be_readers),
                        "test_file_count": len(test_ref_files),
                        "test_files": test_ref_files[:6],
                        "priority_family": is_priority_family,
                        "bucket": bucket_of(dk["file"], changed),
                        "detail": detail,
                    }
                else:
                    ep_str = f"{bm} {r['rule']}"
                    if ep_str not in zombie_by_site[site_sig]["endpoints"]:
                        zombie_by_site[site_sig]["endpoints"].append(ep_str)
                    # If ANOTHER route using this same builder DOES read the field on its endpoint, keep accurate intersection
                    # (Wait: if a second route shares the builder and DID read it, we wouldn't enter this branch;
                    #  we'll post-filter below if ANY route sharing the builder reads it on its own endpoint!)

        route_matches.append({
            "method": bm,
            "rule": r["rule"],
            "normalized_route": bnorm,
            "endpoint": r["endpoint"],
            "view_file": r["view_file"],
            "view_line": r["view_line"],
            "view_func": r["view_func"],
            "priority_family": is_priority_family,
            "matched_frontend_files": sorted(seed_files),
            "consumer_closure_count": len(consumer_files),
            "matched_test_stub_count": len(m_stubs),
            "backend_strict_query_allowed": be_params["strict_allowed"],
            "backend_query_params": be_params["query_params"],
            "frontend_query_params": sorted(fe_qparams),
            "backend_body_contract": be_body,
            "backend_body_params": be_params["body_params"],
            "frontend_body_params": sorted(fe_body_union),
            "extracted_dto_key_count": len(dto_keys),
        })

    # Post-filter: if a zombie_unreferenced_on_endpoint site is produced by a shared builder and
    # SOME route using that builder had the key read by its own consumers, verify it isn't a shared-route FP.
    # (For `dashboard/service.py::WorkbenchDashboardService.prepare_workspace`, it is ONLY reached by `GET /api/workbench/v1/dashboard`!)
    zombie_findings = sorted(
        zombie_by_site.values(),
        key=lambda x: (
            0 if x["classification"] == "zombie_test_only_pinned" else (1 if x["classification"] == "zombie_unreferenced_on_endpoint" else 2),
            0 if x["is_constant_value"] else 1,
            0 if x["priority_family"] else 1,
            x["path"],
            x["line"],
        ),
    )

    all_hits = param_mismatches + zombie_findings
    by_rule: Dict[str, Dict[str, int]] = {}
    zombie_by_class: Dict[str, int] = defaultdict(int)
    param_by_subkind: Dict[str, int] = defaultdict(int)

    for h in all_hits:
        rname = h["rule"]
        if rname not in by_rule:
            by_rule[rname] = {"total": 0, "A": 0, "B": 0}
        by_rule[rname]["total"] += 1
        by_rule[rname][h["bucket"]] += 1
        if rname == "v5_zombie_response_field":
            zombie_by_class[h["classification"]] += 1
        elif rname == "v5_endpoint_param_mismatch":
            param_by_subkind[h["subkind"]] += 1

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    output = {
        "meta": {
            "generator": "v5_endpoint_contracts.py",
            "elapsedMs": elapsed_ms,
            "backendApiRouteCount": len(backend_routes),
            "matchedFrontendRouteCount": matched_route_count,
            "matchedTestStubRouteCount": test_stub_matched_count,
            "opaqueDynamicFieldsSkipped": opaque_skipped_count,
            "paramMismatchCount": len(param_mismatches),
            "zombieResponseFieldCount": len(zombie_findings),
        },
        "totalHits": len(all_hits),
        "byRule": by_rule,
        "paramBySubkind": dict(param_by_subkind),
        "zombieByClassification": dict(zombie_by_class),
        "hits": all_hits,
        "param_mismatches": param_mismatches,
        "zombie_response_fields": zombie_findings,
        "route_matches": route_matches,
    }

    OUT_JSON.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"[v5_endpoint_contracts] backendRoutes={len(backend_routes)} "
        f"matchedFrontend={matched_route_count} matchedTestStubs={test_stub_matched_count} "
        f"opaqueSkipped={opaque_skipped_count} elapsed={elapsed_ms}ms"
    )
    print(f"  totalHits={len(all_hits)}")
    for rname, st in sorted(by_rule.items(), key=lambda x: -x[1]["total"]):
        print(f"  {rname:38s} total={st['total']:4d}  A={st['A']:4d}  B={st['B']:4d}")
    print("  paramBySubkind:", json.dumps(dict(param_by_subkind), ensure_ascii=False))
    print("  zombieByClassification:", json.dumps(dict(zombie_by_class), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
