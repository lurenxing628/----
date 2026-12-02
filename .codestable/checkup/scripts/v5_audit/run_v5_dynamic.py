"""V5 Module 4 Part A Runner: Unified Single-Run Pytest + Branch Coverage + SQL Ledger + AST __code__ Probe.

Runs coverage.py (--branch, dynamic_context=test_function) AND `-p v5_unified_plugin`
in ONE pytest invocation on the EXACT SAME 35 test files, then joins `.coverage_v5`
against the empirical test classification and writes the combined summary into
`/tmp/aps_full_ast_audit/v5_unified_dynamic.json`.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
import types
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

import coverage
import coverage.sqlitedb as _cov_sqlitedb
import pytest

# CRITICAL: Isolate coverage.py's internal SQLite connection from any test or plugin
# that monkeypatches sqlite3.connect!
_real_sqlite_proxy = types.ModuleType("sqlite3_for_coverage")
for _attr in dir(sqlite3):
    setattr(_real_sqlite_proxy, _attr, getattr(sqlite3, _attr))
_cov_sqlitedb.sqlite3 = _real_sqlite_proxy

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

REPO_ROOT = common.REPO_ROOT
AUDIT_DIR = common.OUT_DIR
COV_FILE = os.path.join(AUDIT_DIR, ".coverage_v5")
OUT_JSON = os.path.join(AUDIT_DIR, "v5_unified_dynamic.json")
PUBLISH_LOCK_FILE = os.path.join(AUDIT_DIR, ".v5_publish.lock")
V5_TEST_FILES = list(common.V5_TEST_FILES)


def _publish_artifacts_atomically(
    cov_staging: str,
    out_staging: str,
    *,
    cov_file: str = COV_FILE,
    out_json: str = OUT_JSON,
    lock_file: str = PUBLISH_LOCK_FILE,
) -> None:
    """Serialize dual-file official publication under an exclusive lock so concurrent
    successful runs can never interleave A's JSON with B's `.coverage_v5`."""
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    with open(lock_file, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            os.replace(cov_staging, cov_file)
            os.replace(out_staging, out_json)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _write_cov_config(config_path: str, data_file: str) -> None:
    """Write an instance-isolated coverage config file so concurrent runs never truncate a shared `.coveragerc_v5`."""
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    content = (
        "[run]\n"
        "branch = True\n"
        f"data_file = {data_file}\n"
        "source =\n"
        f"    {os.path.join(REPO_ROOT, 'core')}\n"
        f"    {os.path.join(REPO_ROOT, 'data')}\n"
        f"    {os.path.join(REPO_ROOT, 'web')}\n"
        "dynamic_context = test_function\n"
        "omit =\n"
        "    */tests/*\n"
        "    */__pycache__/*\n"
    )
    with open(config_path, "w", encoding="utf-8") as fh:
        fh.write(content)

HOTSPOT_REL_PATHS = [
    "core/services/workbench/dashboard/analysis.py",
    "core/services/workbench/dashboard/analysis_projection.py",
    "core/models/workbench_resource_table_query.py",
    "core/algorithm_runtime/busy_block_skip.py",
    "core/algorithm_runtime/calendar_timing_memo.py",
    "core/infrastructure/maintenance_lock.py",
    "core/services/workbench/history/metrics.py",
    "core/services/workbench/history/reading.py",
    "core/services/workbench/plan/official_persistence.py",
    "web/routes/workbench/scheduling_jobs.py",
]


def _to_rel(abs_path: str) -> str:
    norm = os.path.normpath(abs_path)
    prefix = os.path.normpath(REPO_ROOT) + os.sep
    if norm.startswith(prefix):
        return norm[len(prefix) :].replace(os.sep, "/")
    return norm


def _write_cov_batch_id(cov_file_path: str, run_batch_id: str) -> None:
    """Persist the same-run batch id inside the `.coverage_v5` SQLite DB so M5 can verify atomic pairing."""
    conn = _real_sqlite_proxy.connect(cov_file_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS v5_batch_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT OR REPLACE INTO v5_batch_meta (key, value) VALUES ('run_batch_id', ?)",
            (run_batch_id,),
        )
        conn.commit()
    finally:
        conn.close()


def _attach_empirical_branch_coverage(
    *,
    report: Dict[str, Any],
    out_json_path: str,
    cov_file_path: str,
    cov_config_path: str,
    published_cov_file_path: str,
    run_batch_id: str,
) -> Dict[str, Any]:
    """Join staging `.coverage_v5` dynamic contexts with the empirical test classification from the same run."""
    report["meta"]["run_batch_id"] = run_batch_id

    emp_tests = report["v5_empirical_test_classification"]["tests"]
    # Build mapping from coverage context string -> empirical class
    # If parametrized tests share one coverage context key, promote real_http_db > real_service_db > pure_unit_or_mock
    rank = {"real_http_db": 3, "real_service_db": 2, "pure_unit_or_mock": 1}
    ctx_to_class: Dict[str, str] = {}
    ctx_short_to_class: Dict[str, str] = {}

    for _nid, trec in emp_tests.items():
        ckey = trec.get("cov_context_key", "")
        cls_name = trec.get("empirical_class", "pure_unit_or_mock")
        if not ckey:
            continue
        prev = ctx_to_class.get(ckey)
        if prev is None or rank[cls_name] > rank[prev]:
            ctx_to_class[ckey] = cls_name
        # Also index by trailing module stem + qualname (e.g. test_commands.test_foo)
        parts = ckey.split(".")
        if len(parts) >= 2:
            short = ".".join(parts[-2:])
            prev_s = ctx_short_to_class.get(short)
            if prev_s is None or rank[cls_name] > rank[prev_s]:
                ctx_short_to_class[short] = cls_name

    def _classify_ctx(ctx: str) -> str:
        if not ctx:
            return "import_or_empty"
        if ctx in ctx_to_class:
            return ctx_to_class[ctx]
        if ctx in ctx_short_to_class:
            return ctx_short_to_class[ctx]
        # Suffix match fallback
        parts = ctx.split(".")
        if len(parts) >= 2:
            short = ".".join(parts[-2:])
            if short in ctx_short_to_class:
                return ctx_short_to_class[short]
        return "unmatched_context"

    cov = coverage.Coverage(data_file=cov_file_path, config_file=cov_config_path)
    cov.load()
    data = cov.get_data()

    all_contexts = sorted(data.measured_contexts())
    ctx_kind_counts = Counter(_classify_ctx(c) for c in all_contexts)
    measured_files = sorted(data.measured_files())

    total_stmts = 0
    total_executed_lines = 0
    total_branches = 0
    total_executed_arcs = 0
    total_missing_branches = 0

    hotspots_detail: Dict[str, Any] = {}
    mock_only_files: List[Dict[str, Any]] = []
    measured_prod_files = 0

    for fpath in measured_files:
        rel = _to_rel(fpath)
        if not (rel.startswith("core/") or rel.startswith("data/") or rel.startswith("web/")):
            continue
        if not os.path.isfile(fpath):
            continue
        measured_prod_files += 1
        analysis = cov._analyze(fpath)
        stmts = analysis.numbers.n_statements
        executed = stmts - analysis.numbers.n_missing
        n_branches = analysis.numbers.n_branches
        n_partial = analysis.numbers.n_partial_branches
        n_missing_br = analysis.numbers.n_missing_branches

        arcs = sorted(data.arcs(fpath) or [])
        ctxs_by_line = data.contexts_by_lineno(fpath) or {}

        real_lines: Set[int] = set()
        mock_only_lines: Set[int] = set()
        for ln, ctx_list in ctxs_by_line.items():
            kinds = {_classify_ctx(c) for c in ctx_list if c}
            if "real_http_db" in kinds or "real_service_db" in kinds:
                real_lines.add(ln)
            elif "pure_unit_or_mock" in kinds:
                mock_only_lines.add(ln)

        mock_only_arcs: List[Tuple[int, int]] = []
        if mock_only_lines or rel in HOTSPOT_REL_PATHS:
            file_ctxs = sorted({c for cl in ctxs_by_line.values() for c in cl if c})
            real_ctxs = [c for c in file_ctxs if _classify_ctx(c) in ("real_http_db", "real_service_db")]
            mock_ctxs = [c for c in file_ctxs if _classify_ctx(c) == "pure_unit_or_mock"]
            real_arc_set: Set[Tuple[int, int]] = set()
            mock_arc_set: Set[Tuple[int, int]] = set()
            if real_ctxs:
                data.set_query_contexts(real_ctxs)
                real_arc_set = set(data.arcs(fpath) or [])
            if mock_ctxs:
                data.set_query_contexts(mock_ctxs)
                mock_arc_set = set(data.arcs(fpath) or [])
            data.set_query_contexts(None)
            mock_only_arcs = sorted(mock_arc_set - real_arc_set)

        total_stmts += stmts
        total_executed_lines += executed
        total_branches += n_branches
        total_executed_arcs += len(arcs)
        total_missing_branches += n_missing_br

        if mock_only_lines or mock_only_arcs:
            mock_only_files.append({
                "file": rel,
                "mock_only_lines_count": len(mock_only_lines),
                "mock_only_arcs_count": len(mock_only_arcs),
                "real_db_lines": len(real_lines),
                "sample_mock_only_lines": sorted(mock_only_lines)[:20],
                "sample_mock_only_arcs": mock_only_arcs[:20],
            })

        if rel in HOTSPOT_REL_PATHS:
            hotspots_detail[rel] = {
                "statements": stmts,
                "executed_lines": executed,
                "line_cov_pct": round((executed / stmts) * 100.0, 2) if stmts else 0.0,
                "branches": n_branches,
                "missing_branches": n_missing_br,
                "partial_branches": n_partial,
                "executed_arcs": arcs,
                "mock_only_lines": sorted(mock_only_lines),
                "mock_only_arcs": mock_only_arcs,
            }

    mock_only_files.sort(key=lambda x: (-x["mock_only_arcs_count"], -x["mock_only_lines_count"]))

    report["branch_coverage_empirical"] = {
        "coverage_file": published_cov_file_path,
        "coverage_version": coverage.__version__,
        "summary": {
            "measured_product_files": measured_prod_files,
            "total_statements": total_stmts,
            "total_executed_lines": total_executed_lines,
            "overall_line_cov_pct": round((total_executed_lines / total_stmts) * 100.0, 2) if total_stmts else 0.0,
            "total_branches": total_branches,
            "total_missing_branches": total_missing_branches,
            "overall_branch_cov_pct": round(((total_branches - total_missing_branches) / total_branches) * 100.0, 2) if total_branches else 0.0,
            "total_executed_arcs": total_executed_arcs,
            "total_coverage_contexts": len(all_contexts),
            "coverage_contexts_by_empirical_class": dict(ctx_kind_counts),
            "files_with_pure_unit_or_mock_only_coverage": len(mock_only_files),
        },
        "hotspots": hotspots_detail,
        "top_mock_only_files": mock_only_files[:40],
    }

    _write_cov_batch_id(cov_file_path, run_batch_id)
    with open(out_json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="V5 Unified Dynamic Runner with Atomic Fail-Before-Publish Staging")
    parser.add_argument(
        "--publish-subset",
        action="store_true",
        help="Allow publishing staging outputs even when running a custom subset of tests.",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="Run into staging paths only; NEVER overwrite official v5_unified_dynamic.json or .coverage_v5.",
    )
    parser.add_argument("test_targets", nargs="*", help="Optional pytest target files (defaults to full 35-file suite).")
    args = parser.parse_args(argv)

    os.chdir(REPO_ROOT)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    if REPO_ROOT not in sys.path:
        sys.path.insert(0, REPO_ROOT)

    test_targets = list(args.test_targets) if args.test_targets else list(V5_TEST_FILES)
    exact_full_targets = common.is_exact_v5_test_args(test_targets)
    if not args.publish_subset and not args.no_publish and not exact_full_targets:
        sys.stderr.write(
            "[run_v5_dynamic] ERROR: refusing to publish non-canonical or nodeid-filtered test_targets "
            "as official full suite (must match exact 35-file V5_TEST_FILES without '::'; "
            "pass --no-publish for staging-only or --publish-subset explicitly); "
            f"official {OUT_JSON} & {COV_FILE} NOT overwritten.\n"
        )
        return 5

    run_batch_id = uuid.uuid4().hex
    staging_tag = f"{os.getpid()}_{run_batch_id[:12]}"
    cov_config_staging = os.path.join(AUDIT_DIR, f".coveragerc_v5.{staging_tag}")
    cov_staging = f"{COV_FILE}.staging.{staging_tag}"
    out_staging = os.path.join(AUDIT_DIR, f"v5_unified_dynamic.staging.{staging_tag}.json")
    pytest_basetemp = os.path.join(AUDIT_DIR, f"pytest_tmp_v5_{staging_tag}")

    _write_cov_config(cov_config_staging, cov_staging)
    os.environ["COVERAGE_FILE"] = cov_staging
    os.environ["V5_UNIFIED_DYNAMIC_OUT"] = out_staging

    try:
        cov = coverage.Coverage(data_file=cov_staging, config_file=cov_config_staging)
        cov.erase()
        cov.start()
        try:
            pytest_args = [
                "-p", "no:cacheprovider",
                f"--basetemp={pytest_basetemp}",
                "-p", "v5_unified_plugin",
                "-q",
                *test_targets,
            ]
            rc = pytest.main(pytest_args)
        finally:
            cov.stop()
            cov.save()

        if rc != 0:
            sys.stderr.write(
                f"[run_v5_dynamic] ERROR: pytest exited with non-zero code {rc}; "
                f"leaving official {OUT_JSON} and {COV_FILE} untouched (staging at {out_staging})\n"
            )
            return int(rc)

        if not os.path.isfile(out_staging) or not os.path.isfile(cov_staging):
            sys.stderr.write(
                f"[run_v5_dynamic] ERROR: expected staging outputs missing ({out_staging}, {cov_staging}); "
                f"leaving official outputs untouched!\n"
            )
            return 2

        with open(out_staging, encoding="utf-8") as fh:
            report = json.load(fh)
        full_suite_verified = report["meta"]["full_suite_verified"] is True
        will_publish = (not args.no_publish) and (args.publish_subset or (exact_full_targets and full_suite_verified))

        try:
            report = _attach_empirical_branch_coverage(
                report=report,
                out_json_path=out_staging,
                cov_file_path=cov_staging,
                cov_config_path=cov_config_staging,
                published_cov_file_path=(COV_FILE if will_publish else cov_staging),
                run_batch_id=run_batch_id,
            )
        except Exception as exc:
            sys.stderr.write(
                f"[run_v5_dynamic] ERROR: post-processing failed ({type(exc).__name__}: {exc}); "
                f"leaving official {OUT_JSON} and {COV_FILE} untouched!\n"
            )
            return 3
    finally:
        if os.path.exists(cov_config_staging):
            os.unlink(cov_config_staging)

    meta = report["meta"]
    if int(meta["tests_failed"]) != 0:
        sys.stderr.write(
            f"[run_v5_dynamic] ERROR: tests_failed={meta['tests_failed']} > 0; "
            f"refusing to publish staging outputs!\n"
        )
        return 4

    uninstalled_probes = [
        x for x in report["v5_ast_code_value_probe"]["setup_log"] if x["install_status"] != "installed"
    ]
    if uninstalled_probes:
        sys.stderr.write(
            f"[run_v5_dynamic] ERROR: {len(uninstalled_probes)} AST probe target(s) not installed "
            f"(stale AST_PROBE_TARGETS binding): {uninstalled_probes}; refusing to publish staging outputs!\n"
        )
        return 6

    if args.no_publish:
        sys.stdout.write(
            f"[run_v5_dynamic] No-publish run succeeded; staging written to {out_staging} & {cov_staging} "
            f"(official {OUT_JSON} & {COV_FILE} NOT overwritten).\n"
        )
        return 0

    if not args.publish_subset and meta["full_suite_verified"] is not True:
        executed_files = meta["executed_test_files"]
        missing_files = sorted(set(V5_TEST_FILES) - set(executed_files))
        sys.stderr.write(
            "[run_v5_dynamic] ERROR: refusing to publish unverified/subset run as official full suite "
            f"(collected={meta['tests_collected']}, selected={meta['tests_selected']}, "
            f"deselected={meta['tests_deselected']}, passed={meta['tests_passed']}, "
            f"executed_files={len(executed_files)}/{len(V5_TEST_FILES)}, missing_files={missing_files[:5]}); "
            f"official {OUT_JSON} & {COV_FILE} NOT overwritten (staging at {out_staging}).\n"
        )
        return 5

    # Exclusive-locked atomic batch publish ONLY after verified full suite (or explicit --publish-subset) passes!
    _publish_artifacts_atomically(cov_staging, out_staging, cov_file=COV_FILE, out_json=OUT_JSON, lock_file=PUBLISH_LOCK_FILE)
    mode_label = "subset (--publish-subset)" if args.publish_subset and not full_suite_verified else "verified full-suite"
    sys.stdout.write(
        f"[run_v5_dynamic] Published {mode_label} artifacts atomically to {OUT_JSON} & {COV_FILE}.\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
