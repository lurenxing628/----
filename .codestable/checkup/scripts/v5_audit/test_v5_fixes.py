#!/usr/bin/env python3
"""Fast unit verification suite for ALL V5 audit fixes (runs in <5s, zero repo writes)."""
from __future__ import annotations

import ast
import copy
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import common  # noqa: E402

AUDIT_DIR = common.OUT_DIR
REPO_ROOT = common.REPO_ROOT
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import v5_endpoint_contracts as m3_ep  # noqa: E402
import v5_integrator_recall_and_packets as m5  # noqa: E402
import v5_schema_and_sql_oracle as m1  # noqa: E402
import v5_static_precision_rules as m2  # noqa: E402
import v5_unified_plugin as m4  # noqa: E402


class TestV5AuditFixes(unittest.TestCase):
    def test_01_h04_post_day_policy_executes_cleanly(self):
        pre_src = m5.git_read_only("show", f"{m5._PRE_FIX_BASELINE_REV}:core/services/scheduler/calendar/day_policy.py").stdout
        self.assertTrue(pre_src.strip(), f"{m5._PRE_FIX_BASELINE_REV} day_policy.py must be readable")
        post_src, exec_ok, ev = m5._build_and_execute_h04_post_day_policy(pre_src)
        self.assertTrue(exec_ok, f"H04_post_day_policy execution failed: {ev}")
        self.assertIn("2026-10-01T17:20:00", ev)
        self.assertNotIn("2026-10-01T18:00:00", ev)
        # Verify static float-drift detector flags pre and 0-flags post
        fa_pre, _ = m5._collect_func_asts_single("core/services/scheduler/calendar/day_policy.py", pre_src)
        fa_post, _ = m5._collect_func_asts_single("core/services/scheduler/calendar/day_policy.py", post_src)
        pre_hits, _ = m2.run_v5_float_drift_threshold(fa_pre, set())
        post_hits, _ = m2.run_v5_float_drift_threshold(fa_post, set())
        self.assertEqual(len(pre_hits), 1)
        self.assertEqual(len(post_hits), 0)

    def test_02_tracked_connection_close_and_failed_begin_immediate(self):
        orig_state = m4._STATE
        st = m4._V5LedgerState()
        st.active = True
        st.current_test = "tests/unit/test_fake.py::test_close"
        m4._STATE = st
        try:
            TrackedConn = m4._DEFAULT_TRACKED_CONN
            # (a) Open write tx then close() without commit -> finalized with end_reason="close" immediately!
            conn = sqlite3.connect(":memory:", factory=TrackedConn, isolation_level=None)
            conn.execute("CREATE TABLE T (id INTEGER PRIMARY KEY, v TEXT)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO T (v) VALUES (?)", ("hello",))
            cid = id(conn)
            self.assertIsNotNone(st.conn_tx[cid].tx_id)
            conn.close()
            self.assertNotIn(cid, st.conn_tx)
            # Fixture-only tx (no product frame) goes to excluded_write_tx_records with end_reason="close", NOT session_end!
            closed_recs = [r for r in (st.write_tx_records + st.excluded_write_tx_records) if r["end_reason"] == "close"]
            self.assertGreaterEqual(len(closed_recs), 1)
            self.assertFalse(any(r["end_reason"] == "session_end" for r in st.write_tx_records))

            # (b) Failed BEGIN IMMEDIATE (database is locked) must NOT create a ghost write-tx!
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                db_path = tf.name
            try:
                c1 = sqlite3.connect(db_path, isolation_level=None, timeout=0.05)
                c1.execute("CREATE TABLE L (id INTEGER PRIMARY KEY)")
                c1.execute("BEGIN IMMEDIATE")
                c2 = sqlite3.connect(db_path, factory=TrackedConn, isolation_level=None, timeout=0.05)
                with self.assertRaises(sqlite3.OperationalError):
                    c2.execute("BEGIN IMMEDIATE")
                c2_st = st.conn_tx.get(id(c2))
                self.assertTrue(c2_st is None or c2_st.tx_id is None, "Failed BEGIN IMMEDIATE must NOT create a ghost tx!")
                c2.close()
                c1.execute("ROLLBACK")
                c1.close()
            finally:
                if os.path.exists(db_path):
                    os.unlink(db_path)
        finally:
            m4._STATE = orig_state

    def test_03_executemany_records_single_bulk_not_n_plus_1(self):
        orig_state = m4._STATE
        st = m4._V5LedgerState()
        st.active = True
        st.current_test = "tests/unit/test_fake.py::test_many"
        m4._STATE = st
        try:
            TrackedConn = m4._DEFAULT_TRACKED_CONN
            conn = sqlite3.connect(":memory:", factory=TrackedConn, isolation_level=None)
            conn.execute("CREATE TABLE B (id INTEGER PRIMARY KEY, x INT)")
            conn.execute("BEGIN IMMEDIATE")
            before_biz = st.business_sql_total
            conn.executemany("INSERT INTO B (x) VALUES (?)", [(i,) for i in range(25)])
            after_biz = st.business_sql_total
            conn.execute("COMMIT")
            conn.close()
            # executemany of 25 rows must be counted as 1 bulk SQL event, NOT 25 row-by-row DML events!
            self.assertEqual(after_biz - before_biz, 1, f"Expected 1 bulk event, got {after_biz - before_biz}")
            self.assertEqual(len(st.n1_dml_agg), 0, "executemany must NEVER produce N+1 DML alerts")
        finally:
            m4._STATE = orig_state

    def test_04_exact_sql_identity_key_distinguishes_literals_and_long_params(self):
        sql_op = "SELECT entity_ref FROM WorkbenchEntityRefs WHERE active=1 AND kind='op_type' ORDER BY 1"
        sql_sup = "SELECT entity_ref FROM WorkbenchEntityRefs WHERE active=1 AND kind='supplier' ORDER BY 1"
        sql_ord2 = "SELECT entity_ref FROM WorkbenchEntityRefs WHERE active=1 AND kind='op_type' ORDER BY 2"
        self.assertNotEqual(m4._exact_sql_hash(sql_op), m4._exact_sql_hash(sql_sup))
        self.assertNotEqual(m4._exact_sql_hash(sql_op), m4._exact_sql_hash(sql_ord2))

        # No 120-char truncation!
        p1 = ["A" * 150 + "1"]
        p2 = ["A" * 150 + "2"]
        self.assertNotEqual(m4._canonical_params_sig(p1), m4._canonical_params_sig(p2))

        # No 64-param cap!
        long1 = list(range(70)) + [1001]
        long2 = list(range(70)) + [1002]
        self.assertNotEqual(m4._canonical_params_sig(long1), m4._canonical_params_sig(long2))

    def test_05_ast_code_probe_single_eval_and_mock_label(self):
        # Verify MagicMock label is "mock:MagicMock"
        self.assertEqual(m4._classify_runtime_value(MagicMock()), "mock:MagicMock")

        # Verify transformed `if` evaluates stateful `__bool__` ONCE (never twice!)
        src = (
            "def _check(obj):\n"
            "    if isinstance(obj, object) and obj:\n"
            "        return 'T'\n"
            "    return 'F'\n"
        )
        tree = ast.parse(src)
        fnode = tree.body[0]
        cloned = copy.deepcopy(fnode)
        tr = m4._V5FnProbeTransformer("test:_check", "test.py", cloned)
        transformed = tr.visit(cloned)
        mod = ast.Module(body=[transformed], type_ignores=[])
        ast.fix_missing_locations(mod)
        code_obj = compile(mod, "<test>", "exec")

        probe_events = []
        def _probe_guard(sid, v):
            b = bool(v)
            probe_events.append((sid, b))
            return b

        ns = {
            "__v5_probe_param": lambda sid, v: None,
            "__v5_probe_guard": _probe_guard,
            "__v5_probe_guard_branch": lambda sid, taken: probe_events.append((sid, taken)),
        }
        exec(code_obj, ns)

        class FlipBool:
            def __init__(self):
                self.calls = 0
            def __bool__(self):
                self.calls += 1
                return self.calls == 1

        fb = FlipBool()
        res = ns["_check"](fb)
        self.assertEqual(res, "T")
        self.assertEqual(fb.calls, 1, f"__bool__ was evaluated {fb.calls} times instead of 1!")
        self.assertEqual(len(probe_events), 1)
        self.assertTrue(probe_events[0][1])
        # Verify NO synthetic `else` block was injected onto the no-else `if` (prevents bogus self-loop arcs!)
        if_nodes = [n for n in ast.walk(transformed) if isinstance(n, ast.If)]
        self.assertEqual(len(if_nodes), 1)
        self.assertEqual(if_nodes[0].orelse, [], "No-else `if` must NOT receive a synthetic orelse block!")

    def test_06_coverage_v5_arc_query_recovers_contexts_and_covered_anchor(self):
        cov_path = os.path.join(AUDIT_DIR, ".coverage_v5")
        dyn_path = os.path.join(AUDIT_DIR, "v5_unified_dynamic.json")
        if not (os.path.isfile(cov_path) and os.path.isfile(dyn_path)):
            self.skipTest(".coverage_v5 or v5_unified_dynamic.json not present")
        with open(dyn_path, encoding="utf-8") as fh:
            dyn = json.load(fh)
        # The same gate also runs inside step 8 (`v5_integrator_recall_and_packets.py` pre-publish), so a fresh
        # out dir where step 1 precedes step 6 still gets this check every chain run.
        oracle = m5.ExactCoverageOracle(cov_path, dyn["v5_empirical_test_classification"]["tests"])
        try:
            ok, detail = m5.verify_coverage_context_matching(oracle)
            self.assertTrue(ok, detail)
        finally:
            oracle.close()

    def test_07_lru_cache_on_method_aliases_and_exclusions(self):
        src = (
            "from functools import lru_cache as lc\n"
            "import functools as ft\n"
            "import custom\n"
            "class Svc:\n"
            "    @lc(maxsize=128)\n"
            "    def bad_alias(self, x): return x\n"
            "    @ft.cache\n"
            "    def bad_ft_cache(self, x): return x\n"
            "    @lc(maxsize=0)\n"
            "    def ok_zero(self, x): return x\n"
            "    @custom.cache\n"
            "    def ok_custom(self, x): return x\n"
            "    @staticmethod\n"
            "    @lc(maxsize=16)\n"
            "    def ok_static(x): return x\n"
        )
        tree = ast.parse(src, filename="demo.py")
        for n in ast.walk(tree):
            for ch in ast.iter_child_nodes(n):
                ch._parent = n
        hits, _ = m2.run_v5_lru_cache_on_method({"demo.py": (tree, src.splitlines())}, set())
        syms = sorted(h["symbol"] for h in hits)
        self.assertEqual(syms, ["Svc.bad_alias", "Svc.bad_ft_cache"], f"Unexpected LRU hits: {syms}")

    def test_08_maythrow_percent_keyerror_and_no_short_method_guessing(self):
        ok, ev = m5._run_synthetic_maythrow_pct_dict_check()
        self.assertTrue(ok, ev)

        # Unknown receiver `.get()` must NOT be assumed pure (must set unk=True -> no false hit)
        src_unk = (
            "def _g(custom_client):\n"
            "    try:\n"
            "        return custom_client.get('url')\n"
            "    except Exception:\n"
            "        return None\n"
        )
        fa, fe = m5._collect_func_asts_single("<syn_unk>", src_unk)
        hits_unk, _ = m2.run_strict_maythrow_analysis(fa, fe, set(), set())
        self.assertEqual(len(hits_unk), 0, f"Unknown receiver `.get()` should be unknown, got {hits_unk}")

    def test_09_float_drift_ignores_reset_var_and_pow2_divisor(self):
        src = (
            "def _ok_reset(spans):\n"
            "    for s, e in spans:\n"
            "        rem = 8.0\n"
            "        rem -= (e - s).total_seconds() / 3600\n"
            "        if rem <= 0: break\n"
            "def _ok_pow2(spans):\n"
            "    rem = 8.0\n"
            "    for s, e in spans:\n"
            "        rem -= (e - s).total_seconds() / 8\n"
            "        if rem <= 0: break\n"
            "def _bad_real(spans):\n"
            "    rem = 8.0\n"
            "    for s, e in spans:\n"
            "        if rem <= 0: break\n"
            "        rem -= (e - s).total_seconds() / 3600\n"
        )
        fa, _ = m5._collect_func_asts_single("<syn_float>", src)
        hits, _ = m2.run_v5_float_drift_threshold(fa, set())
        syms = [h["symbol"] for h in hits]
        self.assertEqual(syms, ["_bad_real"], f"Unexpected float drift hits: {syms}")

    def test_10_m1_partial_index_usable_and_trigger_index_drop(self):
        self.assertTrue(
            m1._is_sqlite_fk_usable_partial_index(
                {"partial": True, "sql": "CREATE INDEX idx_bo_m ON BatchOperations(machine_id) WHERE machine_id IS NOT NULL"},
                ["machine_id"],
            )
        )
        self.assertFalse(
            m1._is_sqlite_fk_usable_partial_index(
                {"partial": True, "sql": "CREATE INDEX idx_bo_m2 ON BatchOperations(machine_id) WHERE status = 'active'"},
                ["machine_id"],
            )
        )
        drop_ok, drop_ev, drop_caught = m5._run_synthetic_trigger_index_drop_check()
        self.assertTrue(drop_ok, f"Synthetic DROP INDEX idx_wb_plan_source_key failed: {drop_ev}")
        self.assertEqual(drop_caught, len(m5.EXPECTED_DROP_IDX_TRIGGERS), drop_ev)

    def test_11_m3_endpoint_envelope_and_guard_exclusion(self):
        self.assertIn("retryable", m3_ep.ENVELOPE_OR_META_KEYS)
        cache = m3_ep.PythonFileCache()
        fnode, _ = m3_ep.find_func_in_file(
            cache,
            "core/services/workbench/dashboard/service.py",
            "WorkbenchDashboardService._not_currently_evaluated",
        )
        self.assertIsNotNone(
            fnode,
            "WorkbenchDashboardService._not_currently_evaluated must exist (NO silent skip!)",
        )
        keys, _ = m3_ep.extract_dto_keys_from_func(cache, "core/services/workbench/dashboard/service.py", fnode)
        dotted = {k["dotted_path"] for k in keys}
        top_keys = {k["key"] for k in keys}
        self.assertNotIn("_guard", top_keys)
        self.assertNotIn("_guard.source_revision", dotted)
        self.assertNotIn("source_revision", {k["key"] for k in keys if k["parent_key"] == "_guard"})
        # Sibling public DTO fields MUST be retained!
        self.assertIn("source_state", top_keys)
        self.assertIn("risk", top_keys)
        self.assertIn("navigation", top_keys)

    def test_12_changed_set_includes_untracked_files(self):
        # Deterministic parser check (independent of host worktree cleanliness)
        parsed = common.parse_git_status_porcelain_z(
            b"?? foo/bar.py\x00?? \xe4\xb8\xad\xe6\x96\x87/note.md\x00R  new.py\x00old.py\x00"
        )
        self.assertEqual(
            parsed,
            [("??", "foo/bar.py"), ("??", "中文/note.md"), ("R ", "new.py")],
        )
        changed = common.load_w1_w4_changed_set()
        self.assertIsInstance(changed, set)
        untracked = common.list_git_untracked_files(REPO_ROOT)
        for u in untracked:
            self.assertIn(u, changed, f"Untracked file {u} missing from changed set!")
        self.assertNotIn("static/workbench/app/main.js", changed)

    def test_13_failed_commit_deferred_fk_keeps_tx_open_and_no_version_bump(self):
        orig_state = m4._STATE
        st = m4._V5LedgerState()
        st.active = True
        st.current_test = "tests/unit/test_fake.py::test_failed_commit_deferred_fk"
        st.current_phase = "call"
        m4._STATE = st
        try:
            TrackedConn = m4._DEFAULT_TRACKED_CONN
            conn = sqlite3.connect(":memory:", factory=TrackedConn, isolation_level=None)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("CREATE TABLE Parent (id INTEGER PRIMARY KEY)")
            conn.execute(
                "CREATE TABLE Child (id INTEGER PRIMARY KEY, pid INTEGER REFERENCES Parent(id) DEFERRABLE INITIALLY DEFERRED)"
            )
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO Child (pid) VALUES (999)")
            cid = id(conn)
            tx_state = st.conn_tx[cid]
            tx_id_before = tx_state.tx_id
            db_id = tx_state.db_id
            ver_before = st.db_commit_seq[db_id]
            self.assertIsNotNone(tx_id_before)

            with self.assertRaises(sqlite3.IntegrityError):
                conn.commit()

            # SQLite keeps the transaction OPEN on deferred FK failure; tx state must NOT be cleared and commit version must NOT bump!
            self.assertTrue(conn.in_transaction, "SQLite tx must still be open after deferred FK IntegrityError")
            self.assertIn(cid, st.conn_tx)
            self.assertEqual(st.conn_tx[cid].tx_id, tx_id_before, "Failed commit must NOT clear active tx_id!")
            self.assertEqual(
                st.db_commit_seq[db_id],
                ver_before,
                f"Failed commit must NOT bump db_commit_seq ({ver_before} -> {st.db_commit_seq[db_id]})!",
            )

            # Rollback closes tx cleanly without bumping commit version
            conn.rollback()
            self.assertFalse(conn.in_transaction)
            self.assertIsNone(st.conn_tx[cid].tx_id)
            self.assertEqual(st.db_commit_seq[db_id], ver_before)
            conn.close()
        finally:
            m4._STATE = orig_state

    def test_14_fail_on_regression_does_not_overwrite_official_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            # Fully self-contained temp OUT_DIR with minimal JSON fixtures (and NO v4_master.json!)
            minimal_inputs = {
                "v5_sql_schema.json": {"hits": [], "stats": {}, "schema_gates": {}, "sqlite_version": "3.35.5"},
                "v5_static_precision.json": {"hits": [], "stats": {}},
                "v5_frontend_v5.json": {"hits": [], "meta": {}},
                "v5_endpoint_contracts.json": {"hits": [], "meta": {}},
                "v5_unified_dynamic.json": {
                    "meta": {},
                    "summary": {},
                    "v5_empirical_test_classification": {"tests": {}},
                },
                "v5_v8_cov.json": {
                    "meta": {
                        "contracts_run": 1,
                        "contracts_passed": 1,
                        "truncation_cap_removed": True,
                        "vendor_excluded_from_app_denominator": True,
                    },
                    "summary": {
                        "covered_app_modules": 1,
                        "total_frontend_app_files_on_disk": 1,
                        "app_module_cov_pct": 100.0,
                        "app_function_cov_pct": 100.0,
                    },
                    "app_modules": [],
                    "untouched_app_modules": [],
                },
            }
            for fname, payload in minimal_inputs.items():
                with open(os.path.join(td, fname), "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)

            sentinel_master = '{"sentinel": "keep_master"}'
            sentinel_report = "# SENTINEL REPORT — MUST NOT BE OVERWRITTEN\n"
            sentinel_pkt = "# SENTINEL PACKET\n"
            pkts_dir = os.path.join(td, "v5_evidence_packets")
            os.makedirs(pkts_dir, exist_ok=True)
            master_p = os.path.join(td, "v5_master.json")
            report_p = os.path.join(td, "V5_FULL_AUDIT_REPORT.md")
            pkt_p = os.path.join(pkts_dir, "V5_EP01_sentinel.md")
            with open(master_p, "w", encoding="utf-8") as fh:
                fh.write(sentinel_master)
            with open(report_p, "w", encoding="utf-8") as fh:
                fh.write(sentinel_report)
            with open(pkt_p, "w", encoding="utf-8") as fh:
                fh.write(sentinel_pkt)

            orig_out = m5.OUT_DIR
            orig_pkts = m5.PACKETS_DIR
            orig_reg = m5.run_14_case_regression
            try:
                m5.OUT_DIR = td
                m5.PACKETS_DIR = pkts_dir
                m5.run_14_case_regression = lambda m1, m2, m3_fe, po_ast: [
                    {"id": "CE-1", "target": "forced_fail", "expectation": "fail", "passed": False, "evidence": "forced_failure"}
                ]
                rc = m5.main(["--fail-on-regression"])
            finally:
                m5.OUT_DIR = orig_out
                m5.PACKETS_DIR = orig_pkts
                m5.run_14_case_regression = orig_reg

            self.assertEqual(rc, 1, "--fail-on-regression must exit 1 on failure")
            with open(master_p, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), sentinel_master)
            with open(report_p, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), sentinel_report)
            with open(pkt_p, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), sentinel_pkt)

    def test_15_h01_detector_catches_select_star_and_excludes_explicit_projection(self):
        # Decoupled from live production repo files: use synthetic in-memory snippets!
        tables = {
            "WorkbenchCommandReceipts": {"json_cols": ["input_json", "outcome_json"]},
            "SchemaVersion": {"json_cols": []},
        }
        pre_src = (
            "class SyntheticRepo(BaseRepository):\n"
            "    def adoption_receipts(self, action, candidate_ref, limit):\n"
            '        return self.iter_rows("SELECT * FROM WorkbenchCommandReceipts WHERE action=? AND context_ref=? ORDER BY committed_at_utc LIMIT ?", (action, candidate_ref, limit))\n'
        )
        post_src = (
            "class SyntheticRepo(BaseRepository):\n"
            "    def adoption_receipts(self, action, candidate_ref, limit):\n"
            '        return self.iter_rows("SELECT request_key, receipt_ref, action, context_ref, committed_at_utc, outcome_json FROM WorkbenchCommandReceipts WHERE action=? AND context_ref=? ORDER BY committed_at_utc LIMIT ?", (action, candidate_ref, limit))\n'
        )
        no_json_src = (
            "class SyntheticRepo(BaseRepository):\n"
            "    def adoption_receipts(self):\n"
            '        return self.iter_rows("SELECT * FROM SchemaVersion", ())\n'
        )
        rel = "data/repositories/synthetic_h01_repo.py"
        pre_hits = m5._run_v5_sql_select_star_unused_json_on_src(rel, pre_src, tables, "adoption_receipts")
        post_hits = m5._run_v5_sql_select_star_unused_json_on_src(rel, post_src, tables, "adoption_receipts")
        no_json_hits = m5._run_v5_sql_select_star_unused_json_on_src(rel, no_json_src, tables, "adoption_receipts")
        self.assertEqual(len(pre_hits), 1, f"Expected 1 hit for SELECT * on JSON table, got {pre_hits}")
        self.assertEqual(pre_hits[0]["table"], "WorkbenchCommandReceipts")
        self.assertEqual(pre_hits[0]["json_cols"], ["input_json", "outcome_json"])
        self.assertEqual(post_hits, [], f"Explicit projection must not trigger H01, got {post_hits}")
        self.assertEqual(no_json_hits, [], f"Table without JSON columns must not trigger H01, got {no_json_hits}")
        # A stale target binding fails loudly instead of returning a vacuous 0-hit negative control.
        with self.assertRaises(RuntimeError):
            m5._run_v5_sql_select_star_unused_json_on_src(rel, pre_src, tables, "no_such_method")

    def test_16_external_out_dir_constraint_and_no_bytecode(self):
        self.assertTrue(sys.dont_write_bytecode, "common.py must disable bytecode writes")
        with self.assertRaises(ValueError):
            common.ensure_external_out_dir(REPO_ROOT, REPO_ROOT)
        with self.assertRaises(ValueError):
            common.ensure_external_out_dir(os.path.join(REPO_ROOT, ".codestable", "tmp_out"), REPO_ROOT)
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(common.ensure_external_out_dir(td, REPO_ROOT), os.path.abspath(td))

    def test_17_standalone_report_without_v4_master_and_honest_v8_contract_text(self):
        master = {
            "meta": {
                "generated_at": "2026-11-27T00:00:00",
                "integrator_elapsed_seconds": 0.1,
                "sqlite_version": "3.35.5",
            },
            "dynamic_meta": {"python_version": "3.8.20"},
            "dynamic_summary": {},
            "v2_v3_v4_v5_evolution": {
                "has_v4_baseline": False,
                "v2": None,
                "v3": None,
                "v4": None,
                "v5": {
                    "total_all_rules": 0,
                    "gate_fast_daily_hits": 0,
                    "gate_nightly_dynamic_hits": 0,
                    "gate_ai_packet_hits": 0,
                    "offline_reference_hits": 0,
                    "retired_v4_noise_hits": 0,
                },
            },
            "regression_14": [
                {"id": "CE-11", "target": "t", "expectation": "e", "passed": True, "evidence": "ev", "drop_idx_caught_triggers": 3},
            ],
            "rule_census": [],
            "findings_status_ledger": [],
            "set_algebra": {
                "n_plus_1": {
                    "select": {
                        "static_total": 0, "dynamic_total": 0, "strict_exact_s_inter_d_static_count": 0,
                        "strict_exact_s_inter_d_dynamic_count": 0, "same_function_only_static_count": 0,
                        "same_function_only_dynamic_count": 0, "s_minus_d_count": 0, "s_minus_d_cov_split": {},
                        "d_minus_s_strict_count": 0,
                        "d_minus_s_breakdown": {
                            "true_prod_loop_miss": 0, "excluded_by_static_bound_or_preload": 0,
                            "same_function_different_loop_line": 0, "batch_or_multi_op_no_loop_frame": 0,
                        },
                        "exact_matches": [],
                    },
                    "dml": {
                        "static_total": 0, "dynamic_total": 0, "strict_exact_s_inter_d_static_count": 0,
                        "strict_exact_s_inter_d_dynamic_count": 0, "same_function_only_static_count": 0,
                        "same_function_only_dynamic_count": 0, "s_minus_d_count": 0, "s_minus_d_cov_split": {},
                        "d_minus_s_strict_count": 0,
                        "d_minus_s_breakdown": {
                            "true_prod_loop_miss": 0, "excluded_by_static_bound_or_preload": 0,
                            "same_function_different_loop_line": 0, "batch_or_multi_op_no_loop_frame": 0,
                        },
                        "exact_matches": [],
                    },
                },
                "true_dynamic_eqp": {
                    "static_true_dynamic_total": 0, "static_true_dynamic_by_op": {},
                    "dynamic_select_sites_total": 0, "dml_write_sites_excluded_from_select_eqp": 0,
                    "strict_exact_select_closed_count": 0, "strict_select_unclosed_count": 0,
                    "unknown_helper_sites_unclosed": 0,
                    "list_subquery_reconciliation": {"static_count": 0, "dynamic_count": 0, "s_inter_d_exact": 0, "s_minus_d": 0, "d_minus_s": 0},
                    "base_table_auto_index_reconciliation": {
                        "static_count": 0, "dynamic_count": 0, "exact_zero_agreement": True,
                        "subquery_auto_index_static_informational": 0, "subquery_auto_index_dynamic_informational": 0,
                    },
                },
                "arc_and_ast_probe": {"total_verified": 0, "verdict_counts": {}, "items": []},
                "tx_write_then_reread": {
                    "static_total": 0, "dynamic_key_matched_total": 0, "strict_s_inter_d_count": 0,
                    "s_minus_d_count": 0, "d_minus_s_count": 0, "dynamic_table_level_unmatched_total": 0,
                },
                "frontend_v8_crosscheck": {
                    "v8_meta": {
                        "covered_app_modules": 0,
                        "total_frontend_app_files_on_disk": 10,
                        "app_module_cov_pct": 0.0,
                        "contracts_passed": 0,
                        "contracts_run": 0,
                    },
                    "v5_js_dead_symbol": {"total": 0, "status_counts": {}},
                    "v5_js_pure_test_only_export": {"total": 0, "status_counts": {}},
                    "v5_js_frozen_dict_dead_keys": {"total": 0, "status_counts": {}},
                },
            },
            "dynamic_highlights": {"top_lock_hold_prod": [], "tx_file_io_product": []},
            "historical_replay_v5": {
                "total_cases": 0, "cases_pre_passed": 0, "case_level_recall_pct": 0.0,
                "total_pre_caught_items": 0, "total_pre_target_items": 0, "per_item_recall_pct": 0.0,
                "cases_post_zero_fp": 0, "negative_control_specificity_pct": 0.0, "total_post_fp_items": 0,
                "cases": [],
            },
            "unflagged_sample_recall_audit": {
                "total_sampled": 0, "seed": 42,
                "population_sizes": {
                    "unflagged_dict_get_literal": 0, "unflagged_is_none_guard": 0,
                    "unflagged_eqp_select_query": 0, "unflagged_except_exception": 0,
                },
                "by_stratum_summary": {},
            },
            "evidence_packets_index": [],
            "zero_pollution_proof": {
                "verification_method": "M5 运行前后 git status --short 清单对比（仅核对 M5 自身运行期间工作区状态是否变化）",
                "has_v4_baseline": False,
                "git_status_v4_start_lines": None,
                "git_status_v5_end_lines": 0,
                "diff_line_count": None,
                "vs_v4_baseline_diff_lines": [],
                "zero_workspace_pollution": None,
                "m5_git_status_unchanged": True,
                "this_run_diff_line_count": 0,
                "end_snapshot_file": "/tmp/fake_end.txt",
            },
        }
        md = m5.render_v5_markdown_report(master)
        self.assertIn("未提供可选 V4 历史基线", md)
        self.assertIn("m5_git_status_unchanged=True", md)
        self.assertNotIn("0/0 契约测试全通过", md)
        self.assertIn("0/0（未执行任何契约测试", md)
        self.assertIn("CE-11 实测捕获 3 条退化触发器", md)

        # v5_frontend_v5.cjs must reject in-repo APS_V5_AUDIT_OUT_DIR before mkdirSync.
        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        fe_script = os.path.join(SCRIPT_DIR, "v5_frontend_v5.cjs")
        in_repo_dir = os.path.join(REPO_ROOT, "evidence", "_v5_should_not_be_created")
        env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=in_repo_dir, APS_V5_REPO_ROOT=REPO_ROOT)
        proc = execute_selected_node(runtime, [fe_script], cwd=REPO_ROOT, env=env, timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("must be outside REPO_ROOT", (proc.stderr or "") + (proc.stdout or ""))
        self.assertFalse(os.path.exists(in_repo_dir))

    def test_18_parse_v8_cov_fails_on_missing_or_failed_inputs_and_counts_app_runtime_react(self):
        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        parser_script = os.path.join(SCRIPT_DIR, "parse_v8_cov_v5.cjs")

        # (a) Empty OUT_DIR must fail with non-zero exit code
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT)
            env.pop("NODE_V8_COVERAGE", None)
            proc = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc.returncode, 0, "parse_v8_cov_v5.cjs must exit non-zero on empty OUT_DIR")

            # (b) Failed contract run must fail with non-zero exit code
            fail_v8_dir = os.path.join(td, "v8_cov_v5_batch-fail")
            os.makedirs(fail_v8_dir, exist_ok=True)
            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "batch-fail",
                        "v8_dump_dir": "v8_cov_v5_batch-fail",
                        "runs": [{"name": "x.cjs", "returncode": 1, "contract_dir": "00_x", "v8_dump_files": ["00_x/cov.json"]}],
                    },
                    fh,
                )
            proc_fail = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_fail.returncode, 0, "parse_v8_cov_v5.cjs must exit non-zero on failed contract run")

            # (b2) Missing v8_batch_id must fail loudly
            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump({"runs": [{"name": "ok.cjs", "returncode": 0, "contract_dir": "00_ok", "v8_dump_files": ["00_ok/cov-1.json"]}]}, fh)
            proc_no_bid = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_no_bid.returncode, 0, "parse_v8_cov_v5.cjs must exit non-zero when v8_batch_id is missing")

            # (c) Valid synthetic V8 dump: relative v8_dump_dir + contract subdir; own shared/runtime/react.js is frontend_app_module
            v8_dir = os.path.join(td, "v8_cov_v5_v8-batch-ok-1")
            contract_dir = os.path.join(v8_dir, "00_ok")
            os.makedirs(contract_dir, exist_ok=True)
            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "v8-batch-ok-1",
                        "v8_dump_dir": "v8_cov_v5_v8-batch-ok-1",
                        "runs": [
                            {
                                "name": "ok.cjs",
                                "returncode": 0,
                                "contract_dir": "00_ok",
                                "v8_dump_files": ["00_ok/cov-1.json"],
                            }
                        ],
                    },
                    fh,
                )
            with open(os.path.join(contract_dir, "cov-1.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "result": [
                            {
                                "url": f"file://{os.path.join(REPO_ROOT, 'frontend/workbench/app/shared/runtime/react.js')}",
                                "functions": [{"functionName": "init", "ranges": [{"startOffset": 0, "endOffset": 10, "count": 1}]}],
                            },
                            {
                                "url": f"file://{os.path.join(REPO_ROOT, 'frontend/vendor/react.production.min.js')}",
                                "functions": [{"functionName": "v", "ranges": [{"startOffset": 0, "endOffset": 10, "count": 1}]}],
                            },
                        ]
                    },
                    fh,
                )
            proc_ok = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertEqual(proc_ok.returncode, 0, f"parse_v8_cov_v5.cjs failed: {proc_ok.stderr}")
            with open(os.path.join(td, "v5_v8_cov.json"), encoding="utf-8") as fh:
                cov = json.load(fh)
            self.assertEqual(cov["meta"]["v8_batch_id"], "v8-batch-ok-1")
            self.assertEqual(cov["meta"]["v8_dump_dir"], "v8_cov_v5_v8-batch-ok-1")
            self.assertNotIn("v8_cov_dir", cov["meta"])
            app_urls = {m["url"] for m in cov["app_modules"]}
            vendor_urls = set(cov["summary"]["vendor_bundles_excluded"])
            self.assertIn("frontend/workbench/app/shared/runtime/react.js", app_urls)
            self.assertNotIn("frontend/workbench/app/shared/runtime/react.js", vendor_urls)
            self.assertIn("frontend/vendor/react.production.min.js", vendor_urls)

            # (d) parse_v8_cov_v5.cjs MUST fail if contract_dir/v8_dump_files is empty, missing, escapes contract_dir, or has orphan files
            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "v8-batch-ok-1",
                        "v8_dump_dir": "v8_cov_v5_v8-batch-ok-1",
                        "runs": [{"name": "ok.cjs", "returncode": 0, "v8_dump_files": ["00_ok/cov-1.json"]}],
                    },
                    fh,
                )
            proc_no_cdir = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_no_cdir.returncode, 0, "Missing contract_dir must fail loudly")

            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "v8-batch-ok-1",
                        "v8_dump_dir": "v8_cov_v5_v8-batch-ok-1",
                        "runs": [{"name": "ok.cjs", "returncode": 0, "contract_dir": "00_ok", "v8_dump_files": []}],
                    },
                    fh,
                )
            proc_empty = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_empty.returncode, 0, "Empty v8_dump_files must fail loudly")

            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "v8-batch-ok-1",
                        "v8_dump_dir": "v8_cov_v5_v8-batch-ok-1",
                        "runs": [
                            {
                                "name": "ok.cjs",
                                "returncode": 0,
                                "contract_dir": "00_ok",
                                "v8_dump_files": ["00_ok/cov-1.json", "00_ok/cov-missing.json"],
                            }
                        ],
                    },
                    fh,
                )
            proc_missing = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_missing.returncode, 0, "Missing registered V8 dump file must fail loudly")

            with open(os.path.join(td, "v8_run_meta_v5.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "v8_batch_id": "v8-batch-ok-1",
                        "v8_dump_dir": "v8_cov_v5_v8-batch-ok-1",
                        "runs": [
                            {
                                "name": "ok.cjs",
                                "returncode": 0,
                                "contract_dir": "00_ok",
                                "v8_dump_files": ["00_ok/cov-1.json"],
                            }
                        ],
                    },
                    fh,
                )
            with open(os.path.join(contract_dir, "cov-extra.json"), "w", encoding="utf-8") as fh:
                json.dump({"result": []}, fh)
            proc_extra = execute_selected_node(runtime, [parser_script], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_extra.returncode, 0, "Unexpected orphan V8 dump file must fail loudly")

    def test_19_run_v5_v8_cov_shares_official_contract_list(self):
        import run_v5_v8_cov

        from tests.workbench.test_ui_refinement_node_contracts import test_shared_ui_node_contract

        expected = None
        for mark in test_shared_ui_node_contract.pytestmark:
            if mark.name == "parametrize" and mark.args[0] == "name":
                expected = tuple(mark.args[1])
        self.assertIsNotNone(expected)
        self.assertEqual(run_v5_v8_cov.load_official_contracts(), expected)

    def test_20_ce14_ast_locates_part_operation_repo_three_subquery_updates(self):
        info = m5._locate_part_operation_repo_subquery_updates()
        self.assertEqual(
            set(info["method_spans"].keys()),
            {"invalidate_op_type_confirmations", "invalidate_supplier_confirmations"},
        )
        updates = info["subquery_updates"]
        self.assertEqual(len(updates), 3, f"Expected 3 subquery UPDATEs, got {updates}")
        self.assertEqual(
            sum(1 for u in updates if u["method"] == "invalidate_op_type_confirmations"),
            1,
        )
        self.assertEqual(
            sum(1 for u in updates if u["method"] == "invalidate_supplier_confirmations"),
            2,
        )
        for u in updates:
            lo, hi = info["method_spans"][u["method"]]
            self.assertTrue(lo <= u["line"] <= hi, f"UPDATE line {u} outside method span {(lo, hi)}")

    def test_21_ce7_runs_real_ts_classifier_on_synthetic_fixture(self):
        ok, ev, hits = m5._run_synthetic_ce7_ts_classifier()
        self.assertTrue(ok, ev)
        by_sym = {h["symbol"]: h["rule"] for h in hits}
        self.assertEqual(
            by_sym,
            {
                "InternalOnlyHelper": "v5_js_internal_only_named_export",
                "PureTestOnlyViews": "v5_js_pure_test_only_export",
                "DeadUnusedExport": "v5_js_dead_symbol",
            },
        )

    def test_22_min10_backend_frontend_post_body_contracts_and_reconciliation(self):
        cache = m3_ep.PythonFileCache()
        cases = [
            (
                "web/routes/workbench/scheduling_jobs.py",
                "accept_scheduling_run",
                {"status": "known", "required": ["input_ref", "request_key", "write_token"], "optional": [], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/operator_machine_permissions.py",
                "operator_machine_confirm",
                {"status": "known", "required": ["input", "request_key", "write_token"], "optional": [], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/system_actions.py",
                "system_config_save",
                {"status": "known", "required": ["input", "request_key", "write_token"], "optional": [], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/system_actions.py",
                "system_file_action",
                {"status": "known", "required": ["input", "write_token"], "optional": [], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/calendars.py",
                "calendar_range_preview",
                {"status": "known", "required": ["input"], "optional": ["replace_preview_ref"], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/run_candidate_adoption.py",
                "run_candidate_adopt_preview",
                {"status": "known", "required": [], "optional": [], "is_empty_object": True},
            ),
            (
                "web/routes/workbench/execution_files.py",
                "field_file_confirm",
                {"status": "known", "required": ["input", "request_key", "write_token"], "optional": [], "is_empty_object": False},
            ),
            (
                "web/routes/workbench/resource_actions.py",
                "resource_import_preview",
                {"status": "unknown", "required": [], "optional": [], "is_empty_object": False},
            ),
        ]
        for vf, fn, expected_contract in cases:
            res = m3_ep.extract_backend_route_params(cache, {"view_file": vf, "view_func": fn})
            self.assertEqual(res["body_contract"], expected_contract, f"{vf}:{fn} -> {res['body_contract']}")

        # Frontend branch-exact top-level JSON key extraction (no nested flattening, no config/backups union!)
        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        fe_script = os.path.join(SCRIPT_DIR, "v5_frontend_v5.cjs")
        node_probe = (
            f"const fs=require('node:fs'), os=require('node:os'), path=require('node:path');"
            f"const mod=require({json.dumps(fe_script)});"
            "const targetRels=['SystemMaintenanceAPI.js','RunJobAPI.js','RunAdoptionAPI.js'];"
            "const {program, checker, modules}=mod.analyzeProductionProgram(targetRels, new Set(targetRels));"
            "const realEps=mod.extractFrontendEndpointsAndProps(program, checker, modules).frontendEndpoints;"
            "const tmp=fs.mkdtempSync(path.join(os.tmpdir(),'aps-v5-min10-'));"
            "try {"
            "  fs.writeFileSync(path.join(tmp,'Nested.js'), "
            "    'export async function run(T){ return T.preview(\"/api/workbench/v1/nested\", { input: { inner_a: 1, deep: { inner_b: 2 } } }, { timeout: 1000 }); }\\n');"
            "  const s=mod.analyzeProductionProgram(['Nested.js'], new Set(['Nested.js']), tmp);"
            "  const synEps=mod.extractFrontendEndpointsAndProps(s.program, s.checker, s.modules).frontendEndpoints;"
            "  process.stdout.write(JSON.stringify({realEps, synEps}));"
            "} finally { fs.rmSync(tmp, {recursive:true, force:true}); }"
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT)
            proc = execute_selected_node(runtime, ["-e", node_probe], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            extracted = json.loads(proc.stdout)

        real_posts = {
            e["normalized_url"]: e
            for e in extracted["realEps"]
            if e["http_method_hint"] == "POST"
        }
        self.assertEqual(
            real_posts["/api/workbench/v1/system/config/save"]["body_keys"],
            ["input", "request_key", "write_token"],
        )
        self.assertEqual(
            real_posts["/api/workbench/v1/system/backups/<PARAM>"]["body_keys"],
            ["input", "write_token"],
        )
        self.assertEqual(
            real_posts["/api/workbench/v1/scheduling/runs/preview"]["body_keys"],
            ["input_ref"],
        )
        self.assertEqual(
            real_posts["/api/workbench/v1/scheduling/runs"]["body_keys"],
            ["input_ref", "request_key", "write_token"],
        )
        self.assertEqual(
            real_posts["/api/workbench/v1/scheduling/candidates/<PARAM>/adopt-preview"]["body_keys"],
            [],
        )
        self.assertTrue(
            real_posts["/api/workbench/v1/scheduling/candidates/<PARAM>/adopt-preview"]["body_is_exact"],
        )
        syn_nested = [e for e in extracted["synEps"] if e["normalized_url"] == "/api/workbench/v1/nested"][0]
        self.assertEqual(syn_nested["body_keys"], ["input"])
        self.assertEqual(syn_nested["body_optional_keys"], [])
        self.assertTrue(syn_nested["body_is_exact"])

        # Reconcile matching vs mismatched top-level envelopes
        backup_route = {
            "method": "POST",
            "rule": "/api/workbench/v1/system/backups/create",
            "normalized_route": "/api/workbench/v1/system/backups/create",
            "view_file": "web/routes/workbench/system_actions.py",
            "view_line": 124,
        }
        backup_be = m3_ep.extract_backend_route_params(cache, {"view_file": "web/routes/workbench/system_actions.py", "view_func": "system_file_action"})["body_contract"]
        self.assertEqual(
            m3_ep.reconcile_body_params(
                backup_route,
                backup_be,
                [real_posts["/api/workbench/v1/system/backups/<PARAM>"]],
                "A",
            ),
            [],
        )
        # If config envelope (with request_key) were sent to backup endpoint -> caught!
        wrong_extra = m3_ep.reconcile_body_params(
            backup_route,
            backup_be,
            [real_posts["/api/workbench/v1/system/config/save"]],
            "A",
        )
        self.assertEqual(
            [(m["subkind"], m["param"], m["contract_role"]) for m in wrong_extra],
            [("frontend_sends_unknown_body_param", "request_key", "body_param")],
        )
        # If backup envelope (missing request_key) were sent to config/save -> caught!
        config_route = {
            "method": "POST",
            "rule": "/api/workbench/v1/system/config/save",
            "normalized_route": "/api/workbench/v1/system/config/save",
            "view_file": "web/routes/workbench/system_actions.py",
            "view_line": 51,
        }
        config_be = m3_ep.extract_backend_route_params(cache, {"view_file": "web/routes/workbench/system_actions.py", "view_func": "system_config_save"})["body_contract"]
        wrong_missing = m3_ep.reconcile_body_params(
            config_route,
            config_be,
            [real_posts["/api/workbench/v1/system/backups/<PARAM>"]],
            "A",
        )
        self.assertEqual(
            [(m["subkind"], m["param"], m["contract_role"]) for m in wrong_missing],
            [("frontend_missing_required_body_param", "request_key", "body_param")],
        )

    def test_23_minor7_and_r3_od15_download_post_trial_and_facets_reconciliation(self):
        # Backend same-file `_body()` helper propagation for resource_table_queries.py
        cache = m3_ep.PythonFileCache()
        rt_cases = [
            (
                "resource_table_query",
                {
                    "status": "known",
                    "required": [],
                    "optional": ["category", "column_filters", "direction", "page", "query", "size", "snapshot_ref", "sort", "status"],
                    "is_empty_object": False,
                },
            ),
            (
                "resource_table_facets",
                {
                    "status": "known",
                    "required": ["column", "scope"],
                    "optional": ["page", "query", "size", "snapshot_ref"],
                    "is_empty_object": False,
                },
            ),
            (
                "resource_table_facet_selection",
                {
                    "status": "known",
                    "required": ["column", "scope"],
                    "optional": ["query", "size", "snapshot_ref"],
                    "is_empty_object": False,
                },
            ),
        ]
        for fn, expected_contract in rt_cases:
            res = m3_ep.extract_backend_route_params(
                cache, {"view_file": "web/routes/workbench/resource_table_queries.py", "view_func": fn}
            )
            self.assertEqual(res["body_contract"], expected_contract, f"{fn} -> {res['body_contract']}")

        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        fe_script = os.path.join(SCRIPT_DIR, "v5_frontend_v5.cjs")
        node_probe = (
            f"const mod=require({json.dumps(fe_script)});"
            "const targetRels=['ActualGanttAPI.js','TrialAPI.js','resource-api.js'];"
            "const {program, checker, modules}=mod.analyzeProductionProgram(targetRels, new Set(targetRels));"
            "const eps=mod.extractFrontendEndpointsAndProps(program, checker, modules).frontendEndpoints;"
            "process.stdout.write(JSON.stringify({exports: Object.keys(mod).sort(), eps}));"
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT)
            proc = execute_selected_node(runtime, ["-e", node_probe], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            extracted = json.loads(proc.stdout)

        # R3-OD15: only active exports remain
        self.assertEqual(extracted["exports"], ["analyzeProductionProgram", "extractFrontendEndpointsAndProps"])

        posts = {
            (e["file"], e["normalized_url"]): e
            for e in extracted["eps"]
            if e["http_method_hint"] == "POST"
        }
        gantt_export = posts[("frontend/workbench/app/ActualGanttAPI.js", "/api/workbench/v1/actual-gantt/export")]
        self.assertEqual(gantt_export["body_status"], "known")

        trial_create = posts[("frontend/workbench/app/TrialAPI.js", "/api/workbench/v1/trial/drafts")]
        trial_action = posts[("frontend/workbench/app/TrialAPI.js", "/api/workbench/v1/trial/drafts/<PARAM>/<PARAM>")]
        for ep_entry in (trial_create, trial_action):
            self.assertEqual(ep_entry["body_status"], "known")
            self.assertEqual(ep_entry["body_keys"], ["input", "request_key", "write_token"])
            self.assertTrue(ep_entry["body_is_exact"])

        facets_ep = posts[("frontend/workbench/app/resource-api.js", "/api/workbench/v1/entities/<PARAM>/facets")]
        self.assertEqual(facets_ep["body_status"], "known")
        self.assertEqual(facets_ep["body_keys"], ["scope"])
        facets_be = m3_ep.extract_backend_route_params(
            cache, {"view_file": "web/routes/workbench/resource_table_queries.py", "view_func": "resource_table_facets"}
        )["body_contract"]
        facets_route = {
            "method": "POST",
            "rule": "/api/workbench/v1/entities/<kind>/facets",
            "normalized_route": "/api/workbench/v1/entities/<PARAM>/facets",
            "view_file": "web/routes/workbench/resource_table_queries.py",
            "view_line": 123,
        }
        self.assertEqual(m3_ep.reconcile_body_params(facets_route, facets_be, [facets_ep], "A"), [])

    def test_24_minor8_run_batch_id_binding_rejects_mismatched_or_missing_pair(self):
        import run_v5_dynamic as dyn_runner

        with tempfile.TemporaryDirectory() as td:
            cov_db = os.path.join(td, ".coverage_v5")
            conn = sqlite3.connect(cov_db)
            try:
                conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
                conn.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
                conn.execute("CREATE TABLE arc (file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER)")
                conn.commit()
            finally:
                conn.close()

            # Missing batch_id on both sides -> rejected
            oracle = m5.ExactCoverageOracle(cov_db, {})
            try:
                ok, detail = m5.verify_dynamic_batch_binding(oracle, {"meta": {}})
                self.assertFalse(ok)
                self.assertIn("missing run_batch_id", detail)
            finally:
                oracle.close()

            # Stamp batch_id into .coverage_v5 -> mismatch, subset, deselected rejected; verified full suite accepted
            dyn_runner._write_cov_batch_id(cov_db, "batch-aaa111")
            oracle = m5.ExactCoverageOracle(cov_db, {})
            try:
                self.assertEqual(oracle.read_run_batch_id(), "batch-aaa111")
                full_meta = {
                    "run_batch_id": "batch-aaa111",
                    "full_suite_verified": True,
                    "raw_args_exact_files": True,
                    "per_file_ast_verified": True,
                    "tests_deselected": 0,
                    "tests_passed": 715,
                    "tests_failed": 0,
                    "executed_test_files": list(common.V5_TEST_FILES),
                }
                ok_bad, detail_bad = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "run_batch_id": "batch-bbb222"}}
                )
                self.assertFalse(ok_bad)
                self.assertIn("mismatch", detail_bad)

                ok_unverified, detail_unverified = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "full_suite_verified": False}}
                )
                self.assertFalse(ok_unverified)
                self.assertIn("full_suite_verified", detail_unverified)

                ok_raw_args, detail_raw_args = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "raw_args_exact_files": False}}
                )
                self.assertFalse(ok_raw_args)
                self.assertIn("raw_args_exact_files", detail_raw_args)

                ok_per_file, detail_per_file = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "per_file_ast_verified": False}}
                )
                self.assertFalse(ok_per_file)
                self.assertIn("per_file_ast_verified", detail_per_file)

                ok_desel, detail_desel = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "tests_deselected": 1}}
                )
                self.assertFalse(ok_desel)
                self.assertIn("deselected", detail_desel)

                ok_subset, detail_subset = m5.verify_dynamic_batch_binding(
                    oracle, {"meta": {**full_meta, "executed_test_files": [common.V5_TEST_FILES[0]]}}
                )
                self.assertFalse(ok_subset)
                self.assertIn("executed_test_files mismatch", detail_subset)

                ok_good, detail_good = m5.verify_dynamic_batch_binding(oracle, {"meta": full_meta})
                self.assertTrue(ok_good, detail_good)
                self.assertEqual(detail_good, "batch-aaa111")
            finally:
                oracle.close()

    def test_25_min14_actual_gantt_facets_and_field_relative_post_downloads(self):
        # ① Backend cross-module constant sets: actual_gantt.py imports COHORT_KEYS & VIEW_KEYS
        cache = m3_ep.PythonFileCache()
        ws_be = m3_ep.extract_backend_route_params(
            cache, {"view_file": "web/routes/workbench/actual_gantt.py", "view_func": "actual_gantt_workspace"}
        )["body_contract"]
        exp_be = m3_ep.extract_backend_route_params(
            cache, {"view_file": "web/routes/workbench/actual_gantt.py", "view_func": "actual_gantt_export"}
        )["body_contract"]
        expected_cohort = [
            "batch_ids", "plan_finish_date_from", "plan_finish_date_to", "plan_ref",
            "range_end", "range_start", "resource_ref", "resource_type", "snapshot_ref", "source", "task_ref",
        ]
        expected_export = sorted(expected_cohort + ["format", "late_filter", "local_query", "selected_task_ref"])
        self.assertEqual(ws_be, {"status": "known", "required": [], "optional": expected_cohort, "is_empty_object": False})
        self.assertEqual(exp_be, {"status": "known", "required": [], "optional": expected_export, "is_empty_object": False})

        # ①②③ Frontend cross-module caller body propagation & FieldAPI relative POST downloads
        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        fe_script = os.path.join(SCRIPT_DIR, "v5_frontend_v5.cjs")
        target_rels = [
            "ActualGanttAPI.js",
            "ActualGanttWorkspace.jsx",
            "ActualGanttContract.js",
            "resource-api.js",
            "ResourceTableFilter.jsx",
            "FieldAPI.js",
            "FieldFiles.jsx",
        ]
        node_probe = (
            f"const mod=require({json.dumps(fe_script)});"
            f"const rels={json.dumps(target_rels)};"
            "const {program, checker, modules}=mod.analyzeProductionProgram(rels, new Set(rels));"
            "const eps=mod.extractFrontendEndpointsAndProps(program, checker, modules).frontendEndpoints;"
            "process.stdout.write(JSON.stringify(eps));"
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT)
            proc = execute_selected_node(runtime, ["-e", node_probe], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            eps = json.loads(proc.stdout)

        posts = {(e["file"], e["normalized_url"]): e for e in eps if e["http_method_hint"] == "POST"}

        # ① ActualGantt workspace & export POST body fields (R5-OD04: browser read omits snapshot_ref, export keeps it)
        ws_fe = posts[("frontend/workbench/app/ActualGanttAPI.js", "/api/workbench/v1/actual-gantt")]
        self.assertEqual(ws_fe["body_status"], "known")
        expected_ws_fe_cohort = [k for k in expected_cohort if k != "snapshot_ref"]
        self.assertEqual(sorted(set(ws_fe["body_keys"]) | set(ws_fe["body_optional_keys"])), expected_ws_fe_cohort)
        ws_route = {
            "method": "POST", "rule": "/api/workbench/v1/actual-gantt", "normalized_route": "/api/workbench/v1/actual-gantt",
            "view_file": "web/routes/workbench/actual_gantt.py", "view_line": 57,
        }
        self.assertEqual(m3_ep.reconcile_body_params(ws_route, ws_be, [ws_fe], "A"), [])

        exp_fe = posts[("frontend/workbench/app/ActualGanttAPI.js", "/api/workbench/v1/actual-gantt/export")]
        self.assertEqual(exp_fe["body_status"], "known")
        self.assertEqual(sorted(set(exp_fe["body_keys"]) | set(exp_fe["body_optional_keys"])), expected_export)
        exp_route = {
            "method": "POST", "rule": "/api/workbench/v1/actual-gantt/export", "normalized_route": "/api/workbench/v1/actual-gantt/export",
            "view_file": "web/routes/workbench/actual_gantt.py", "view_line": 65,
        }
        self.assertEqual(m3_ep.reconcile_body_params(exp_route, exp_be, [exp_fe], "A"), [])

        # ② Frontend facets & facet-selection spread fields (`column`, `scope`, `query`, `page`, `size`, `snapshot_ref`)
        facets_fe = posts[("frontend/workbench/app/resource-api.js", "/api/workbench/v1/entities/<PARAM>/facets")]
        self.assertEqual(facets_fe["body_status"], "known")
        self.assertEqual(facets_fe["body_keys"], ["column", "page", "query", "scope", "size"])
        self.assertEqual(facets_fe["body_optional_keys"], ["snapshot_ref"])
        self.assertTrue(facets_fe["body_is_exact"])
        facets_be = m3_ep.extract_backend_route_params(
            cache, {"view_file": "web/routes/workbench/resource_table_queries.py", "view_func": "resource_table_facets"}
        )["body_contract"]
        facets_route = {
            "method": "POST", "rule": "/api/workbench/v1/entities/<kind>/facets",
            "normalized_route": "/api/workbench/v1/entities/<PARAM>/facets",
            "view_file": "web/routes/workbench/resource_table_queries.py", "view_line": 123,
        }
        self.assertEqual(m3_ep.reconcile_body_params(facets_route, facets_be, [facets_fe], "A"), [])

        # ③ FieldAPI relative-path POST downloads (`/execution/files/template` and `/execution/files/export`)
        for leaf in ("template", "export"):
            key = ("frontend/workbench/app/FieldAPI.js", f"/api/workbench/v1/execution/files/{leaf}")
            self.assertIn(key, posts, f"Missing FieldAPI relative POST download endpoint {key}; got {sorted(posts)}")
            self.assertEqual(posts[key]["body_status"], "known")
            self.assertIn("snapshot_ref", posts[key]["body_keys"])

    def test_26_major3_min17_od39_od40_audit_hygiene(self):
        import inspect

        import run_v5_dynamic as dyn_runner

        # MAJOR 3: AST dynamically locates PartRepository.create write (Parts) and trigger ref read (WorkbenchEntityRefs)
        loc = m5._locate_part_repo_create_reread()
        self.assertEqual(loc["rel"], "data/repositories/part_repo.py")
        self.assertEqual(loc["symbol"], "PartRepository.create")
        self.assertIsNotNone(loc["write_line"])
        self.assertIsNotNone(loc["stmt_line"])
        self.assertIsNotNone(loc["sql_line"])
        self.assertLess(loc["write_line"], loc["stmt_line"])
        # Schema identity trigger target map includes Parts -> WorkbenchEntityRefs
        trig_targets = m2._load_schema_identity_trigger_targets()
        self.assertIn("WorkbenchEntityRefs", trig_targets.get("Parts", set()))

        # MIN17 + OD-39: _boot_eqp_memory_db boots cleanly from schema.sql and excludes partial unique indexes (partial == 1)
        m4._SCHEMA_META_LOADED = False
        m4._SCHEMA_KEY_SETS.clear()
        m4._ensure_schema_metadata()
        self.assertEqual(m4._SCHEMA_KEY_SETS.get("WorkbenchEntityRefs"), [frozenset({"ref"})])
        self.assertEqual(m4._SCHEMA_KEY_SETS.get("WorkbenchPlanSourceRefs"), [frozenset({"ref"})])

        # OD-40: dead parameters removed
        self.assertNotIn("write_end_snapshot", inspect.signature(m5.check_git_hygiene).parameters)
        self.assertNotIn("pytest_exit_code", inspect.signature(dyn_runner._attach_empirical_branch_coverage).parameters)

    def test_27_r6_blk1_maj3_od66_min15_od71_dynamic_trigger_reread_and_packets(self):
        from core.infrastructure.schema_declaration import load_schema_sql
        from core.infrastructure.sqlite_udf import configure_connection
        from core.models.part import Part
        from data.repositories.part_repo import PartRepository

        # R5-BLK1 + R6-MIN01: AST locates SchedulePlanQueryRepository.list_schedule_rows & WorkbenchProcessQueryRepository.part_table_summaries (no hardcoded line floor)
        ce1_span = m5._locate_method_span(
            "data/repositories/schedule_plan_query_repo.py", "SchedulePlanQueryRepository", "list_schedule_rows"
        )
        self.assertIsNotNone(ce1_span)
        self.assertGreater(ce1_span[0], 0)
        self.assertLess(ce1_span[0], ce1_span[1])
        ce2_span = m5._locate_method_span(
            "data/repositories/workbench_process_query_repo.py", "WorkbenchProcessQueryRepository", "part_table_summaries"
        )
        self.assertIsNotNone(ce2_span)
        self.assertLess(ce2_span[0], ce2_span[1])

        # R5-OD71: live maintenance_lock.py has 0 overbroad except hits, while _PRE_FIX_BASELINE_REV catches it
        live_ml_src = common.read_source("core/infrastructure/maintenance_lock.py")
        fa_live, fe_live = m5._collect_func_asts_single("core/infrastructure/maintenance_lock.py", live_ml_src)
        live_ml_hits, _ = m2.run_strict_maythrow_analysis(fa_live, fe_live, set(), set())
        self.assertEqual(live_ml_hits, [], f"Live maintenance_lock.py must have 0 overbroad except hits, got {live_ml_hits}")

        pre_ml_src = m5.git_read_only("show", f"{m5._PRE_FIX_BASELINE_REV}:core/infrastructure/maintenance_lock.py").stdout
        fa_pre, fe_pre = m5._collect_func_asts_single("core/infrastructure/maintenance_lock.py", pre_ml_src)
        pre_ml_hits, _ = m2.run_strict_maythrow_analysis(fa_pre, fe_pre, set(), set())
        self.assertTrue(
            any("_apply_maintenance_lock_token" in str(h.get("symbol", "")) and sorted(h.get("may_throw", [])) == ["TypeError", "ValueError"] for h in pre_ml_hits),
            f"Baseline maintenance_lock.py must be caught with ['TypeError', 'ValueError'], got {pre_ml_hits}",
        )

        # R5-MAJ3: M4 dynamic plugin captures real PartRepository.create trigger-derived reread (Parts -> WorkbenchEntityRefs)
        orig_state = m4._STATE
        st = m4._V5LedgerState()
        st.active = True
        st.current_test = "tests/unit/test_r6_maj3.py::test_part_create_trigger_reread"
        st.current_phase = "call"
        m4._STATE = st
        try:
            conn = sqlite3.connect(":memory:", factory=m4._DEFAULT_TRACKED_CONN, isolation_level=None)
            conn.row_factory = sqlite3.Row
            configure_connection(conn)
            conn.executescript(load_schema_sql())
            conn.execute("BEGIN IMMEDIATE")
            repo = PartRepository(conn)
            created_ref = repo.create(
                Part(part_no="P-R6-MAJ3", part_name="测试零件", route_raw="10-车", route_parsed="yes", remark="")
            )
            conn.execute("COMMIT")
            conn.close()
            self.assertTrue(created_ref)
            derived_recs = [
                rec for rec in st.tx_wr_key_matched.values()
                if rec.get("write_table") == "Parts"
                and rec.get("table") == "WorkbenchEntityRefs"
                and rec.get("reread_kind") == "trigger_or_derived_reread"
            ]
            self.assertEqual(len(derived_recs), 1, f"Expected 1 Parts->WorkbenchEntityRefs derived reread, got {list(st.tx_wr_key_matched.values())}")
            self.assertEqual(derived_recs[0]["matched_pk_col"], "Parts.part_no->WorkbenchEntityRefs.entity_key")
            self.assertIn("k:P-R6-MAJ3", derived_recs[0]["sample_matched_keys"])
            self.assertEqual(derived_recs[0]["match_tier"], "trigger_or_derived_reread")
        finally:
            m4._STATE = orig_state

        # R5-OD66 + R6-MAJ2 + R6-MIN01: EP18 binds PartRepository.create span, EP06 uses non-empty snippet + M1/M4 `callsites`
        with tempfile.TemporaryDirectory() as td:
            orig_pkts = m5.PACKETS_DIR
            m5.PACKETS_DIR = td
            try:
                po_ast = m5._locate_part_operation_repo_subquery_updates()
                ce6_loc = m5._locate_part_repo_create_reread()
                base_m1 = {"hits": [], "stats": {"select_star_all_json_consumed_excluded_count": 0}}
                base_m2 = {"hits": []}
                # EP16 is a positive control over `WorkbenchTerms.js` frozen-dict hits: the fixture supplies one.
                base_m3_fe = {"hits": [{
                    "rule": "v5_js_frozen_dict_dead_keys",
                    "path": "frontend/workbench/app/WorkbenchTerms.js",
                    "line": 10,
                    "status": "test_snapshot_only",
                }]}
                base_m3_ep = {"zombie_response_fields": [], "param_mismatches": []}
                base_arc = {"items": []}
                m4_empty = {
                    "call_stack_intern": [],
                    "summary": {
                        "same_request_dup_true_cross_callsite_patterns": 0,
                        "cross_snapshot_tear_confirmed_patterns": 0,
                        "cross_snapshot_tear_candidates_patterns": 0,
                    },
                    "v5_dyn_same_request_dup_sql": {"true_same_request_dup": [], "legit_recheck_after_write_or_lock": []},
                    "v5_dyn_n_plus_1_varying_params": {"dml_hotspots": []},
                    "v5_dyn_cross_snapshot_tear": {"confirmed_cross_snapshot_tear": [], "legit_protocol_negative_controls": []},
                    "v5_dyn_tx_write_then_reread": {"key_matched": []},
                    "v5_dyn_eqp": {"list_subquery_full_index_scans": []},
                }
                ep_locs = m5._locate_shared_ep_positions()
                reg_ce6_pass = [{"id": "CE-6", "passed": True, "evidence": "write_table='Parts', table='WorkbenchEntityRefs', reread_kind='trigger_or_derived_reread'"}]
                ep06_empty = m5._summarize_ep06_status(base_m1, m4_empty, ep_locs)
                fk_empty = {"baseline_rev": m5._PRE_FIX_BASELINE_REV, "hits": [], "open": [], "verified": [], "verdict_counts": {v: 0 for v in m1.FK_ACCESS_VERDICTS}, "fixed_since_baseline": [], "baseline_gaps_no_longer_fk": []}
                idx_empty = m5.generate_20_evidence_packets(base_m1, base_m2, base_m3_fe, base_m3_ep, m4_empty, base_arc, po_ast, ep_locs, reg_ce6_pass, ep06_empty, fk_empty)
                ep06_entry = next(p for p in idx_empty if p["id"] == "V5_EP06")
                self.assertEqual(ep06_entry["category"], "resolved_historical_defect")
                with open(ep06_entry["file"], encoding="utf-8") as fh:
                    ep06_md = fh.read()
                self.assertIn("FIXED_IN_WORKSPACE", ep06_md)
                self.assertIn("WorkbenchPreflightFactsRepository", ep06_md)
                self.assertNotIn("workbench_preflight_facts_repo.py:131", ep06_md)

                # EP06 must detect M4 `callsites` (plural!) in both packet AND findings ledger
                m4_ep06_hit = copy.deepcopy(m4_empty)
                m4_ep06_hit["v5_dyn_eqp"]["list_subquery_full_index_scans"] = [
                    {"callsites": ["data/repositories/workbench_preflight_facts_repo.py:99"]}
                ]
                ep06_hit = m5._summarize_ep06_status(base_m1, m4_ep06_hit, ep_locs)
                idx_ep06_dyn = m5.generate_20_evidence_packets(base_m1, base_m2, base_m3_fe, base_m3_ep, m4_ep06_hit, base_arc, po_ast, ep_locs, reg_ce6_pass, ep06_hit, fk_empty)
                self.assertEqual(next(p for p in idx_ep06_dyn if p["id"] == "V5_EP06")["category"], "new_candidate_sql_perf")
                ledger_ep06_dyn = m5._build_dynamic_findings_ledger(base_m2, base_m3_ep, m4_ep06_hit, base_arc, ep_locs, ep06_hit, fk_empty)
                self.assertEqual(next(x for x in ledger_ep06_dyn if x["ep"] == "V5_EP06")["status"], "CONFIRMED_OPEN")

                ep18_entry = next(p for p in idx_empty if p["id"] == "V5_EP18")
                with open(ep18_entry["file"], encoding="utf-8") as fh:
                    ep18_md_empty = fh.read()
                self.assertIn("未观测到", ep18_md_empty)

                # Record from another file/line outside PartRepository.create must NOT be attributed to EP18
                m4_wrong_site = copy.deepcopy(m4_empty)
                m4_wrong_site["v5_dyn_tx_write_then_reread"]["key_matched"] = [
                    {
                        "write_table": "Parts",
                        "table": "WorkbenchEntityRefs",
                        "reread_kind": "trigger_or_derived_reread",
                        "write_file": "data/repositories/other_repo.py",
                        "read_file": "data/repositories/other_repo.py",
                        "write_line": 10,
                        "read_line": 12,
                        "matched_pk_col": "Parts.part_no->WorkbenchEntityRefs.entity_key",
                        "sample_matched_keys": ["k:P-OTHER"],
                        "count": 2,
                    }
                ]
                idx_wrong = m5.generate_20_evidence_packets(base_m1, base_m2, base_m3_fe, base_m3_ep, m4_wrong_site, base_arc, po_ast, ep_locs, reg_ce6_pass, ep06_empty, fk_empty)
                with open(next(p for p in idx_wrong if p["id"] == "V5_EP18")["file"], encoding="utf-8") as fh:
                    ep18_md_wrong = fh.read()
                self.assertIn("未观测到", ep18_md_wrong)

                # Record inside PartRepository.create span IS attributed to EP18
                m4_observed = copy.deepcopy(m4_empty)
                m4_observed["v5_dyn_tx_write_then_reread"]["key_matched"] = [
                    {
                        "write_table": "Parts",
                        "table": "WorkbenchEntityRefs",
                        "reread_kind": "trigger_or_derived_reread",
                        "write_file": ce6_loc["rel"],
                        "read_file": ce6_loc["rel"],
                        "write_line": ce6_loc["write_line"],
                        "read_line": ce6_loc["stmt_line"],
                        "matched_pk_col": "Parts.part_no->WorkbenchEntityRefs.entity_key",
                        "sample_matched_keys": ["k:P-R6-MAJ3"],
                        "count": 3,
                    }
                ]
                idx_obs = m5.generate_20_evidence_packets(base_m1, base_m2, base_m3_fe, base_m3_ep, m4_observed, base_arc, po_ast, ep_locs, reg_ce6_pass, ep06_empty, fk_empty)
                with open(next(p for p in idx_obs if p["id"] == "V5_EP18")["file"], encoding="utf-8") as fh:
                    ep18_md_obs = fh.read()
                self.assertIn("实测捕获 1 组", ep18_md_obs)
                self.assertIn("Parts.part_no->WorkbenchEntityRefs.entity_key", ep18_md_obs)
            finally:
                m5.PACKETS_DIR = orig_pkts

    def test_28_r6_min11_min12_facets_domain_and_field_downloads_full_reconciliation(self):
        cache = m3_ep.PythonFileCache()

        # R6-OD12: no duplicate hand-written RESOURCE_ENTITY_KINDS in v5_endpoint_contracts.py
        self.assertFalse(hasattr(m3_ep, "RESOURCE_ENTITY_KINDS"))

        # R5-MIN12: backend cross-module `field_read` + `normalize_scope` extracts complete contract for template & export
        expected_opt = sorted([
            "batch_ids", "operation_ref", "page", "plan_finish_date_from", "plan_finish_date_to",
            "plan_ref", "query", "range_end", "range_start", "resource_ref", "resource_type",
            "size", "source", "state", "task_ref",
        ])
        for fn in ("field_file_template", "field_file_export"):
            res = m3_ep.extract_backend_route_params(
                cache, {"view_file": "web/routes/workbench/execution_files.py", "view_func": fn}
            )
            self.assertEqual(
                res["body_contract"],
                {"status": "known", "required": ["snapshot_ref"], "optional": expected_opt, "is_empty_object": False},
                f"{fn} -> {res['body_contract']}",
            )

        # R5-MIN11 + R5-MIN12 frontend extraction (single source of truth from resource-api.js)
        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        fe_script = os.path.join(SCRIPT_DIR, "v5_frontend_v5.cjs")
        target_rels = [
            "resource-api.js",
            "FieldAPI.js",
            "FieldFiles.jsx",
            "FieldWorkspace.jsx",
            "FieldFilters.jsx",
        ]
        node_probe = (
            f"const mod=require({json.dumps(fe_script)});"
            f"const rels={json.dumps(target_rels)};"
            "const {program, checker, modules}=mod.analyzeProductionProgram(rels, new Set(rels));"
            "const eps=mod.extractFrontendEndpointsAndProps(program, checker, modules).frontendEndpoints;"
            "process.stdout.write(JSON.stringify(eps));"
        )
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT)
            proc = execute_selected_node(runtime, ["-e", node_probe], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            eps = json.loads(proc.stdout)

        posts = {(e["file"], e["normalized_url"]): e for e in eps if e["http_method_hint"] == "POST"}
        res_facets = posts[("frontend/workbench/app/resource-api.js", "/api/workbench/v1/entities/<PARAM>/facets")]
        expected_resource_kinds = sorted([
            "material", "op_type", "machine", "operator", "supplier", "machine_group", "shift_profile",
        ])
        self.assertEqual(res_facets["url_param_domains"], {"4": expected_resource_kinds})
        self.assertIsNone(
            m3_ep.routes_match(
                "/api/workbench/v1/entities/batches/facets",
                "/api/workbench/v1/entities/<PARAM>/facets",
                res_facets["url_param_domains"],
            )
        )
        self.assertIsNone(
            m3_ep.routes_match(
                "/api/workbench/v1/entities/parts/facets",
                "/api/workbench/v1/entities/<PARAM>/facets",
                res_facets["url_param_domains"],
            )
        )
        self.assertEqual(
            m3_ep.routes_match(
                "/api/workbench/v1/entities/<PARAM>/facets",
                "/api/workbench/v1/entities/<PARAM>/facets",
                res_facets["url_param_domains"],
            ),
            "exact",
        )

        expected_fe_opt = sorted([
            "batch_ids", "plan_finish_date_from", "plan_finish_date_to", "plan_ref",
            "query", "range_end", "range_start", "resource_ref", "resource_type", "state",
        ])
        for leaf, fn in (("template", "field_file_template"), ("export", "field_file_export")):
            fe_ep = posts[("frontend/workbench/app/FieldAPI.js", f"/api/workbench/v1/execution/files/{leaf}")]
            self.assertEqual(fe_ep["body_status"], "known")
            self.assertEqual(fe_ep["body_keys"], ["snapshot_ref"])
            self.assertEqual(fe_ep["body_optional_keys"], expected_fe_opt)
            self.assertTrue(fe_ep["body_is_exact"])
            be_body = m3_ep.extract_backend_route_params(
                cache, {"view_file": "web/routes/workbench/execution_files.py", "view_func": fn}
            )["body_contract"]
            route = {
                "method": "POST",
                "rule": f"/api/workbench/v1/execution/files/{leaf}",
                "normalized_route": f"/api/workbench/v1/execution/files/{leaf}",
                "view_file": "web/routes/workbench/execution_files.py",
                "view_line": 178,
            }
            self.assertEqual(m3_ep.reconcile_body_params(route, be_body, [fe_ep], "A"), [])

    def test_29_r6_min13_min14_od67_od68_od69_publish_lock_v8_binding_and_hygiene(self):
        import inspect

        import run_v5_dynamic as dyn_runner

        # R5-MIN13: exclusive-locked dual-file atomic publish
        with tempfile.TemporaryDirectory() as td:
            cov_s = os.path.join(td, ".coverage_v5.staging.1")
            out_s = os.path.join(td, "v5_unified_dynamic.staging.1.json")
            cov_f = os.path.join(td, ".coverage_v5")
            out_f = os.path.join(td, "v5_unified_dynamic.json")
            lock_f = os.path.join(td, ".v5_publish.lock")
            with open(cov_s, "w", encoding="utf-8") as fh:
                fh.write("cov-batch-1")
            with open(out_s, "w", encoding="utf-8") as fh:
                fh.write('{"meta": {"run_batch_id": "1"}}')
            dyn_runner._publish_artifacts_atomically(cov_s, out_s, cov_file=cov_f, out_json=out_f, lock_file=lock_f)
            self.assertTrue(os.path.isfile(lock_f))
            self.assertFalse(os.path.exists(cov_s))
            self.assertFalse(os.path.exists(out_s))
            with open(cov_f, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "cov-batch-1")
            with open(out_f, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["meta"]["run_batch_id"], "1")

        # R5-MIN14 + R6-MAJ1: M5 verifies v8_run_meta_v5.json <-> v5_v8_cov.json batch binding AND exclusive dump dir ownership
        with tempfile.TemporaryDirectory() as td:
            ok_missing, msg_missing = m5.verify_v8_batch_binding(td, {"meta": {"v8_batch_id": "b1"}})
            self.assertFalse(ok_missing)
            self.assertIn("missing v8_run_meta_v5.json", msg_missing)

            b1_dir = os.path.join(td, "v8_cov_v5_b1")
            os.makedirs(os.path.join(b1_dir, "00_a"), exist_ok=True)
            with open(os.path.join(b1_dir, "00_a", "cov-1.json"), "w", encoding="utf-8") as fh:
                json.dump({"result": []}, fh)

            meta_p = os.path.join(td, "v8_run_meta_v5.json")
            good_meta = {
                "v8_batch_id": "b1",
                "v8_dump_dir": "v8_cov_v5_b1",
                "runs": [{"name": "a.cjs", "returncode": 0, "contract_dir": "00_a", "v8_dump_files": ["00_a/cov-1.json"]}],
            }
            good_v8 = {"meta": {"v8_batch_id": "b1", "v8_dump_dir": "v8_cov_v5_b1", "v8_dump_files_count": 1}}
            with open(meta_p, "w", encoding="utf-8") as fh:
                json.dump(good_meta, fh)
            ok_mis, msg_mis = m5.verify_v8_batch_binding(td, {"meta": {**good_v8["meta"], "v8_batch_id": "b2"}})
            self.assertFalse(ok_mis)
            self.assertIn("mismatch", msg_mis)

            ok_good, detail_good = m5.verify_v8_batch_binding(td, good_v8)
            self.assertTrue(ok_good, detail_good)
            self.assertEqual(detail_good, "b1")

            # Relocating entire OUT_DIR to another directory still verifies cleanly (relative v8_dump_dir)
            with tempfile.TemporaryDirectory() as td_reloc:
                import shutil
                reloc_dst = os.path.join(td_reloc, "moved")
                shutil.copytree(td, reloc_dst)
                ok_reloc, detail_reloc = m5.verify_v8_batch_binding(reloc_dst, good_v8)
                self.assertTrue(ok_reloc, detail_reloc)
                self.assertEqual(detail_reloc, "b1")

            # Missing contract_dir must be rejected
            with open(meta_p, "w", encoding="utf-8") as fh:
                json.dump({**good_meta, "runs": [{"name": "a.cjs", "returncode": 0, "v8_dump_files": ["00_a/cov-1.json"]}]}, fh)
            ok_no_cdir, msg_no_cdir = m5.verify_v8_batch_binding(td, good_v8)
            self.assertFalse(ok_no_cdir)
            self.assertIn("contract_dir", msg_no_cdir)
            with open(meta_p, "w", encoding="utf-8") as fh:
                json.dump(good_meta, fh)

            # Extra unowned dump file on disk must be rejected
            with open(os.path.join(b1_dir, "00_a", "cov-orphan.json"), "w", encoding="utf-8") as fh:
                json.dump({"result": []}, fh)
            ok_orphan, msg_orphan = m5.verify_v8_batch_binding(td, good_v8)
            self.assertFalse(ok_orphan)
            self.assertIn("mismatch on disk", msg_orphan)
            os.unlink(os.path.join(b1_dir, "00_a", "cov-orphan.json"))

            with open(meta_p, "w", encoding="utf-8") as fh:
                json.dump({**good_meta, "runs": [{"name": "a.cjs", "returncode": 1, "contract_dir": "00_a", "v8_dump_files": ["00_a/cov-1.json"]}]}, fh)
            ok_failed, msg_failed = m5.verify_v8_batch_binding(td, good_v8)
            self.assertFalse(ok_failed)
            self.assertIn("failed contract runs", msg_failed)

        # R5-OD67: body_statements_pure_raise alias removed
        conn, tables, _, triggers, _ = m1.build_in_memory_schema([])
        try:
            trig_stats, _ = m1.run_trigger_eqp_gate(conn, triggers, tables)
            self.assertIn("body_statements_pure_raise_skipped", trig_stats)
            self.assertNotIn("body_statements_pure_raise", trig_stats)
        finally:
            conn.close()

        # R5-OD68: _ensure_schema_metadata fails loudly instead of swallowing Exception
        orig_boot = m4._boot_eqp_memory_db
        orig_loaded = m4._SCHEMA_META_LOADED
        try:
            m4._SCHEMA_META_LOADED = False

            def _boom():
                raise RuntimeError("schema boot boom")

            m4._boot_eqp_memory_db = _boom
            with self.assertRaises(RuntimeError):
                m4._ensure_schema_metadata()
            self.assertFalse(m4._SCHEMA_META_LOADED)
        finally:
            m4._boot_eqp_memory_db = orig_boot
            m4._SCHEMA_META_LOADED = orig_loaded

        # R5-OD69 + R6-OD12: unused parameters & constant removed
        self.assertNotIn("m4", inspect.signature(m5.run_14_case_regression).parameters)
        self.assertNotIn("fe_data", inspect.signature(m3_ep.discover_extra_frontend_route_bindings).parameters)
        self.assertNotIn("via", inspect.signature(m4._extract_col_bound_keys).parameters)
        self.assertNotIn("n1_rec", inspect.signature(m5.generate_20_evidence_packets).parameters)
        self.assertFalse(hasattr(m4, "_TRIVIAL_KEY_VALS"))

    def test_30_r7_blk1_maj1_maj2_min01_min11_od12_complete_closure(self):
        import pathlib
        import subprocess

        import run_v5_v8_cov as v8_runner

        from core.infrastructure.schema_declaration import load_schema_sql
        from core.infrastructure.sqlite_udf import configure_connection
        from core.models.supplier import Supplier
        from data.repositories.machine_repo import MachineRepository
        from data.repositories.supplier_repo import SupplierRepository
        from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

        # (1) R6-MAJ2: Same-code Machine('M1') vs Supplier('M1') NEVER misattributes Machine lookup to Suppliers trigger!
        orig_state = m4._STATE
        st = m4._V5LedgerState()
        st.active = True
        st.current_test = "tests/unit/test_r7_maj2.py::test_machine_vs_supplier_same_code"
        st.current_phase = "call"
        m4._STATE = st
        try:
            conn = sqlite3.connect(":memory:", factory=m4._DEFAULT_TRACKED_CONN, isolation_level=None)
            conn.row_factory = sqlite3.Row
            configure_connection(conn)
            conn.executescript(load_schema_sql())
            # Tx 1: create Machine M1 via production MachineRepository
            conn.execute("BEGIN IMMEDIATE")
            MachineRepository(conn).create("M1", {"name": "一号机"})
            conn.execute("COMMIT")
            # Tx 2: create Supplier M1 via production SupplierRepository, then read BOTH machine M1 and supplier M1
            conn.execute("BEGIN IMMEDIATE")
            SupplierRepository(conn).create(Supplier(supplier_id="M1", name="同号外协商"))
            id_repo = WorkbenchIdentityRepository(conn)
            machine_id = id_repo.find_active("machine", "M1")
            supplier_id = id_repo.find_active("supplier", "M1")
            conn.execute("COMMIT")
            conn.close()
            self.assertIsNotNone(machine_id)
            self.assertIsNotNone(supplier_id)
            self.assertNotEqual(machine_id.ref, supplier_id.ref)
            derived_recs = [
                rec for rec in st.tx_wr_key_matched.values()
                if rec.get("write_table") == "Suppliers"
                and rec.get("table") == "WorkbenchEntityRefs"
                and rec.get("reread_kind") == "trigger_or_derived_reread"
            ]
            self.assertEqual(len(derived_recs), 1, f"Expected exactly 1 Suppliers->WorkbenchEntityRefs match, got {derived_recs}")
            self.assertEqual(derived_recs[0]["count"], 1, f"Machine M1 read must NOT be counted as Supplier reread: {derived_recs[0]}")
            self.assertEqual(derived_recs[0]["matched_entity_kind"], "supplier")
        finally:
            m4._STATE = orig_state

        # (2) R6-BLK1: PYTEST_ADDOPTS="-k ..." MUST be refused (non-zero exit) and NEVER overwrite official artifacts
        with tempfile.TemporaryDirectory() as td:
            sentinel_json = os.path.join(td, "v5_unified_dynamic.json")
            sentinel_cov = os.path.join(td, ".coverage_v5")
            with open(sentinel_json, "w", encoding="utf-8") as fh:
                fh.write('{"sentinel": "official-keep"}')
            with open(sentinel_cov, "w", encoding="utf-8") as fh:
                fh.write("official-cov-keep")
            env = dict(
                os.environ,
                APS_V5_AUDIT_OUT_DIR=td,
                APS_V5_REPO_ROOT=REPO_ROOT,
                PYTHONDONTWRITEBYTECODE="1",
                PYTEST_ADDOPTS="-k test_build_schedule_config_snapshot_rejects_missing_repo_fields",
            )
            proc = subprocess.run(
                [sys.executable, "-B", os.path.join(SCRIPT_DIR, "run_v5_dynamic.py")],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 5, f"Expected rc=5 for -k filtered run; got rc={proc.returncode}\nSTDERR={proc.stderr}\nSTDOUT={proc.stdout}")
            self.assertIn("refusing to publish unverified/subset run", proc.stderr)
            self.assertEqual(pathlib.Path(sentinel_json).read_text(encoding="utf-8"), '{"sentinel": "official-keep"}')
            self.assertEqual(pathlib.Path(sentinel_cov).read_text(encoding="utf-8"), "official-cov-keep")
            # Instance-isolated .coveragerc_v5.* must be cleaned up after exit
            leftover_rc = [f for f in os.listdir(td) if f.startswith(".coveragerc_v5")]
            self.assertEqual(leftover_rc, [], f"Leftover .coveragerc_v5 files: {leftover_rc}")
            staging_jsons = [f for f in os.listdir(td) if f.startswith("v5_unified_dynamic.staging.")]
            self.assertEqual(len(staging_jsons), 1)
            staging_meta = json.loads(pathlib.Path(td, staging_jsons[0]).read_text(encoding="utf-8"))["meta"]
            self.assertFalse(staging_meta["full_suite_verified"])
            self.assertGreater(staging_meta["tests_deselected"], 0)
            self.assertEqual(staging_meta["tests_selected"], 1)

        # (3) R6-MAJ1: _publish_v8_artifacts_atomically cleans superseded published dir WITHOUT touching active peer dir
        with tempfile.TemporaryDirectory() as td:
            out_p = pathlib.Path(td)
            dir_old = out_p / "v8_cov_v5_old111"
            dir_peer = out_p / "v8_cov_v5_peer222"
            dir_new = out_p / "v8_cov_v5_new333"
            for d in (dir_old, dir_peer, dir_new):
                d.mkdir()
            run_meta = out_p / "v8_run_meta_v5.json"
            cov_json = out_p / "v5_v8_cov.json"
            run_meta.write_text(json.dumps({"v8_batch_id": "old111", "v8_dump_dir": "v8_cov_v5_old111"}), encoding="utf-8")
            st_meta = out_p / ".meta.staging.json"
            st_cov = out_p / ".cov.staging.json"
            st_meta.write_text(json.dumps({"v8_batch_id": "new333", "v8_dump_dir": "v8_cov_v5_new333"}), encoding="utf-8")
            st_cov.write_text(json.dumps({"meta": {"v8_batch_id": "new333", "v8_dump_dir": "v8_cov_v5_new333"}}), encoding="utf-8")
            pub_state = {"published": False}
            v8_runner._publish_v8_artifacts_atomically(
                st_meta,
                st_cov,
                batch_v8_dir=dir_new,
                publish_state=pub_state,
                out_dir=out_p,
                run_meta_path=run_meta,
                cov_json_path=cov_json,
                lock_path=out_p / ".v5_v8_publish.lock",
            )
            self.assertTrue(pub_state["published"])
            self.assertFalse(dir_old.exists(), "Previously published superseded batch dir must be removed")
            self.assertTrue(dir_new.exists(), "Newly published batch dir must remain")
            self.assertTrue(dir_peer.exists(), "Concurrent in-progress peer batch dir MUST NOT be deleted")

        # (4) R6-MIN01 + R6-MIN11: EP05 exact raise line, EP08 shared AST span, Dashboard check_batch_ref, real base auto-index count
        ep_locs = m5._locate_shared_ep_positions()
        ep05_src_lines = common.read_source("core/services/scheduler/run/optimizer/graph/iterated_greedy_reference.py").splitlines()
        self.assertIn("raise search.last_decode_skip", ep05_src_lines[ep_locs["ep05_line"] - 1])

        dash_params, _, is_exact = m3_ep.extract_branch_exact_frontend_params(
            {"method": "GET", "normalized_route": "/api/workbench/v1/dashboard"}, []
        )
        self.assertTrue(is_exact)
        self.assertIn("check_batch_ref", dash_params)
        self.assertIn("check_item_ref", dash_params)

        fake_m1 = {
            "hits": [],
            "by_rule": {"v5_eqp_base_table_auto_index": {"total": 2, "A": 1, "B": 1, "schema": 0}},
            "schema_gates": {
                "fk_missing_child_index": {"total_foreign_keys": 0, "missing_by_access_verdict": {v: 0 for v in m1.FK_ACCESS_VERDICTS}},
                "schema_check_enum_mismatch": {"mismatch_hits": 0},
                "trigger_eqp_regression": {
                    "triggers_analyzed": 0,
                    "trigger_scan_findings": 0,
                    "body_statements_eqp_run": 0,
                    "when_subqueries_analyzed": 0,
                    "body_statements_pure_raise_skipped": 0,
                    "statements_eqp_ok": 0,
                    "statements_eqp_error_count": 0,
                },
            },
            "stats": {
                "select_star_all_json_consumed_excluded_count": 0,
                "temp_btree_excluded_overflow_guard": [],
                "temp_btree_excluded_inner_limit": [],
                "subquery_auto_index_site_count": 4,
            },
        }
        fake_m4 = {
            "summary": {
                "same_request_dup_true_cross_callsite_patterns": 0,
                "cross_snapshot_tear_confirmed_patterns": 0,
                "cross_snapshot_tear_candidates_patterns": 0,
                "cross_snapshot_tear_explicit_clue_patterns": 0,
                "cross_snapshot_tear_unwrapped_clue_patterns": 0,
                "tx_file_io_product_patterns": 0,
            },
            "v5_dyn_eqp": {
                "base_table_automatic_indexes": [{"sql_norm": "SELECT 1"}],
                "subquery_automatic_indexes": [],
            },
        }
        census = m5.build_v5_rule_census(
            fake_m1,
            {"by_rule": {}, "stats": {"lru_cache_on_method": {"total_lru_or_cache_decorated": 0}}},
            {"byRule": {}, "frozenDictSplit": {"totally_dead": 0, "test_snapshot_only": 0}, "meta": {"dualImportModuleCount": 0}},
            {"byRule": {}, "param_mismatches": [], "zombieByClassification": {"zombie_totally_dead": 0, "zombie_test_only_pinned": 0, "zombie_unreferenced_on_endpoint": 0}, "meta": {"opaqueDynamicFieldsSkipped": 0}},
            fake_m4,
            {"select": {"strict_exact_s_inter_d_static_count": 0, "same_function_only_static_count": 0}, "dml": {"strict_exact_s_inter_d_static_count": 0, "strict_exact_s_inter_d_dynamic_count": 0, "dynamic_total": 0}},
            {"by_rule_verdicts": {}},
        )
        auto_row = next(r for r in census if r["rule"] == "v5_eqp_base_table_auto_index")
        self.assertEqual(auto_row["total"], 2)
        self.assertEqual(auto_row["A"], 1)
        self.assertEqual(auto_row["B"], 1)
        self.assertIn("静态 2 / 动态 1", auto_row["evidence_note"])

    def test_31_r8_final_closure_blk1_maj1_maj3_min3_min4_over_defense(self):
        import ast as _ast
        import fcntl
        import inspect
        import pathlib
        import shutil
        import subprocess
        import threading
        import time

        import run_v5_dynamic as dyn_runner
        import run_v5_v8_cov as v8_runner

        from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime

        # (1) R6-BLK1: count_ast_test_defs positive on all 35 files; 35 `file::test_one` nodeids rejected with rc=5
        nodeid_35 = []
        for rel in common.V5_TEST_FILES:
            cnt = common.count_ast_test_defs(rel)
            self.assertGreater(cnt, 0, f"Expected >0 AST test defs in {rel}")
            tree = _ast.parse(common.read_source(rel), filename=rel)
            first_fn = next(
                n.name for n in tree.body
                if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef)) and n.name.startswith("test_")
            )
            nodeid_35.append(f"{rel}::{first_fn}")

        with tempfile.TemporaryDirectory() as td:
            sentinel_json = pathlib.Path(td, "v5_unified_dynamic.json")
            sentinel_cov = pathlib.Path(td, ".coverage_v5")
            sentinel_json.write_text('{"sentinel": "keep-r8"}', encoding="utf-8")
            sentinel_cov.write_text("cov-keep-r8", encoding="utf-8")
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT, PYTHONDONTWRITEBYTECODE="1")
            env.pop("PYTEST_ADDOPTS", None)
            proc = subprocess.run(
                [sys.executable, "-B", os.path.join(SCRIPT_DIR, "run_v5_dynamic.py"), *nodeid_35],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 5, f"Expected rc=5 for 35 ::nodeids; got {proc.returncode}\n{proc.stderr}")
            self.assertEqual(sentinel_json.read_text(encoding="utf-8"), '{"sentinel": "keep-r8"}')
            self.assertEqual(sentinel_cov.read_text(encoding="utf-8"), "cov-keep-r8")

            # Also verify plugin sets raw_args_exact_files=False & per_file_ast_verified=False on --no-publish ::nodeid run
            proc_np = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    os.path.join(SCRIPT_DIR, "run_v5_dynamic.py"),
                    "--no-publish",
                    "tests/config/test_config_field_spec_contract.py::test_build_schedule_config_snapshot_rejects_missing_repo_fields",
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_np.returncode, 0, proc_np.stderr or proc_np.stdout)
            staging_jsons = [f for f in os.listdir(td) if f.startswith("v5_unified_dynamic.staging.")]
            self.assertEqual(len(staging_jsons), 1)
            st_meta = json.loads(pathlib.Path(td, staging_jsons[0]).read_text(encoding="utf-8"))["meta"]
            self.assertFalse(st_meta["raw_args_exact_files"])
            self.assertFalse(st_meta["per_file_ast_verified"])
            self.assertFalse(st_meta["full_suite_verified"])

        # (2) Direct `pytest -p v5_unified_plugin` without V5_UNIFIED_DYNAMIC_OUT writes .direct.<pid>.json, never official JSON
        with tempfile.TemporaryDirectory() as td:
            official_json = pathlib.Path(td, "v5_unified_dynamic.json")
            official_json.write_text('{"sentinel": "official-direct-keep"}', encoding="utf-8")
            env = dict(
                os.environ,
                APS_V5_AUDIT_OUT_DIR=td,
                APS_V5_REPO_ROOT=REPO_ROOT,
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONPATH=f"{SCRIPT_DIR}{os.pathsep}{REPO_ROOT}",
            )
            env.pop("V5_UNIFIED_DYNAMIC_OUT", None)
            env.pop("PYTEST_ADDOPTS", None)
            proc_direct = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-p",
                    "no:cacheprovider",
                    f"--basetemp={os.path.join(td, 'basetemp')}",
                    "-p",
                    "v5_unified_plugin",
                    "-q",
                    "tests/config/test_config_field_spec_contract.py::test_build_schedule_config_snapshot_rejects_missing_repo_fields",
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_direct.returncode, 0, proc_direct.stderr or proc_direct.stdout)
            self.assertEqual(official_json.read_text(encoding="utf-8"), '{"sentinel": "official-direct-keep"}')
            direct_files = [f for f in os.listdir(td) if f.startswith("v5_unified_dynamic.direct.") and f.endswith(".json")]
            self.assertEqual(len(direct_files), 1, f"Expected 1 direct isolated json, got {os.listdir(td)}")

        # (3) R6-MAJ1: M5 LOCK_SH readers block during concurrent LOCK_EX publish -> zero cross-batch tearing
        with tempfile.TemporaryDirectory() as td:
            out_p = pathlib.Path(td)
            dyn_lock = out_p / ".v5_publish.lock"
            v8_lock = out_p / ".v5_v8_publish.lock"
            # Seed batch A for M4a & M4b
            (out_p / "v5_unified_dynamic.json").write_text(json.dumps({"meta": {"run_batch_id": "A"}}), encoding="utf-8")
            (out_p / ".coverage_v5").write_text("cov-A", encoding="utf-8")
            dir_a = out_p / "v8_cov_v5_A"
            (dir_a / "00_a").mkdir(parents=True)
            (dir_a / "00_a" / "c1.json").write_text('{"result": []}', encoding="utf-8")
            (out_p / "v8_run_meta_v5.json").write_text(
                json.dumps({"v8_batch_id": "A", "v8_dump_dir": "v8_cov_v5_A", "runs": [{"name": "a.cjs", "returncode": 0, "contract_dir": "00_a", "v8_dump_files": ["00_a/c1.json"]}]}),
                encoding="utf-8",
            )
            (out_p / "v5_v8_cov.json").write_text(
                json.dumps({"meta": {"v8_batch_id": "A", "v8_dump_dir": "v8_cov_v5_A", "v8_dump_files_count": 1}}),
                encoding="utf-8",
            )

            # Hold LOCK_EX on dyn_lock while updating A -> B, start M5 reader thread, release after atomic swap
            m4_result = {}
            with open(dyn_lock, "a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                t_dyn = threading.Thread(
                    target=lambda: m4_result.setdefault("res", m5.load_dynamic_snapshot_locked(td))
                )
                t_dyn.start()
                time.sleep(0.05)
                self.assertNotIn("res", m4_result, "LOCK_SH reader must block while LOCK_EX publisher is active")
                (out_p / "v5_unified_dynamic.json").write_text(json.dumps({"meta": {"run_batch_id": "B"}}), encoding="utf-8")
                (out_p / ".coverage_v5").write_text("cov-B", encoding="utf-8")
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                t_dyn.join(timeout=5)
            m4_loaded, snap_path = m4_result["res"]
            try:
                self.assertEqual(m4_loaded["meta"]["run_batch_id"], "B")
                self.assertEqual(pathlib.Path(snap_path).read_text(encoding="utf-8"), "cov-B")
            finally:
                if os.path.exists(snap_path):
                    os.unlink(snap_path)

            # Hold LOCK_EX on v8_lock while updating A -> B, verify M5 LOCK_SH sees coherent batch B
            v8_result = {}
            with open(v8_lock, "a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                t_v8 = threading.Thread(
                    target=lambda: v8_result.setdefault("res", m5.load_and_verify_v8_snapshot_locked(td))
                )
                t_v8.start()
                time.sleep(0.05)
                self.assertNotIn("res", v8_result, "M5 V8 LOCK_SH reader must block while LOCK_EX publisher is active")
                dir_b = out_p / "v8_cov_v5_B"
                (dir_b / "00_b").mkdir(parents=True)
                (dir_b / "00_b" / "c2.json").write_text('{"result": []}', encoding="utf-8")
                (out_p / "v8_run_meta_v5.json").write_text(
                    json.dumps({"v8_batch_id": "B", "v8_dump_dir": "v8_cov_v5_B", "runs": [{"name": "b.cjs", "returncode": 0, "contract_dir": "00_b", "v8_dump_files": ["00_b/c2.json"]}]}),
                    encoding="utf-8",
                )
                (out_p / "v5_v8_cov.json").write_text(
                    json.dumps({"meta": {"v8_batch_id": "B", "v8_dump_dir": "v8_cov_v5_B", "v8_dump_files_count": 1}}),
                    encoding="utf-8",
                )
                shutil.rmtree(dir_a)
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                t_v8.join(timeout=5)
            v8_loaded, v8_ok, v8_detail = v8_result["res"]
            self.assertTrue(v8_ok, v8_detail)
            self.assertEqual(v8_detail, "B")
            self.assertEqual(v8_loaded["meta"]["v8_batch_id"], "B")

        # (4) R6-MAJ1: standalone parse_v8_cov_v5.cjs CAS rejects stale overwrite when batch B publishes concurrently + rejects --out/--meta inside REPO_ROOT
        runtime = select_node_runtime(os.environ, explicit_node=(os.environ.get("APS_V5_NODE_BIN") or "").strip() or None)
        parser_script = os.path.join(SCRIPT_DIR, "parse_v8_cov_v5.cjs")
        with tempfile.TemporaryDirectory() as td:
            out_p = pathlib.Path(td)
            dir_a = out_p / "v8_cov_v5_batchA"
            (dir_a / "00_ok").mkdir(parents=True)
            (dir_a / "00_ok" / "cov-1.json").write_text(
                json.dumps({
                    "result": [{
                        "url": f"file://{os.path.join(REPO_ROOT, 'frontend/workbench/app/shared/runtime/react.js')}",
                        "functions": [{"functionName": "init", "ranges": [{"startOffset": 0, "endOffset": 10, "count": 1}]}],
                    }]
                }),
                encoding="utf-8",
            )
            meta_a = {
                "v8_batch_id": "batchA",
                "v8_dump_dir": "v8_cov_v5_batchA",
                "runs": [{"name": "ok.cjs", "returncode": 0, "contract_dir": "00_ok", "v8_dump_files": ["00_ok/cov-1.json"]}],
            }
            (out_p / "v8_run_meta_v5.json").write_text(json.dumps(meta_a), encoding="utf-8")
            env = dict(os.environ, APS_V5_AUDIT_OUT_DIR=td, APS_V5_REPO_ROOT=REPO_ROOT, APS_V5_PYTHON_BIN=sys.executable)
            env.pop("NODE_V8_COVERAGE", None)

            # (4a) --out inside REPO_ROOT and --meta inside REPO_ROOT must be rejected without writing
            bad_repo_out = os.path.join(REPO_ROOT, "v5_should_never_exist.json")
            proc_bad_out = execute_selected_node(runtime, [parser_script, "--out", bad_repo_out], cwd=REPO_ROOT, env=env, timeout=30)
            self.assertNotEqual(proc_bad_out.returncode, 0)
            self.assertFalse(os.path.exists(bad_repo_out))
            proc_bad_meta = execute_selected_node(
                runtime, [parser_script, "--meta", os.path.join(REPO_ROOT, "pyproject.toml")], cwd=REPO_ROOT, env=env, timeout=30
            )
            self.assertNotEqual(proc_bad_meta.returncode, 0)

            # (4b) Concurrent CAS abort: hold LOCK_EX while parser starts on batchA, publish batchB before releasing lock
            lock_p = out_p / ".v5_v8_publish.lock"
            with open(lock_p, "a+", encoding="utf-8") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                proc_cas = subprocess.Popen(
                    [runtime.realpath, parser_script],
                    cwd=REPO_ROOT,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if list(out_p.glob("v5_v8_cov.json.*.tmp")) or proc_cas.poll() is not None:
                        break
                    time.sleep(0.02)
                # Publish batch B while parser is blocked waiting for LOCK_EX
                (out_p / "v8_run_meta_v5.json").write_text(
                    json.dumps({**meta_a, "v8_batch_id": "batchB", "v8_dump_dir": "v8_cov_v5_batchB"}),
                    encoding="utf-8",
                )
                (out_p / "v5_v8_cov.json").write_text('{"meta": {"v8_batch_id": "batchB"}}', encoding="utf-8")
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                _, cas_err = proc_cas.communicate(timeout=15)
            self.assertNotEqual(proc_cas.returncode, 0, "Stale standalone parser MUST abort when official batch changed")
            self.assertIn("CAS publish aborted", cas_err)
            self.assertEqual(json.loads((out_p / "v5_v8_cov.json").read_text(encoding="utf-8"))["meta"]["v8_batch_id"], "batchB")
            self.assertEqual(list(out_p.glob("v5_v8_cov.json.*.tmp")), [])

        # (5) R6-MAJ1: SIGINT/error during old-dir cleanup after dual os.replace keeps new batch dir intact; invalid APS_V5_NODE_BIN creates zero batch dir
        with tempfile.TemporaryDirectory() as td:
            out_p = pathlib.Path(td)
            dir_old = out_p / "v8_cov_v5_oldA"
            dir_new = out_p / "v8_cov_v5_newB"
            dir_old.mkdir()
            dir_new.mkdir()
            run_meta = out_p / "v8_run_meta_v5.json"
            cov_json = out_p / "v5_v8_cov.json"
            run_meta.write_text(json.dumps({"v8_batch_id": "oldA", "v8_dump_dir": "v8_cov_v5_oldA"}), encoding="utf-8")
            st_meta = out_p / ".meta.staging.json"
            st_cov = out_p / ".cov.staging.json"
            st_meta.write_text(json.dumps({"v8_batch_id": "newB", "v8_dump_dir": "v8_cov_v5_newB"}), encoding="utf-8")
            st_cov.write_text(json.dumps({"meta": {"v8_batch_id": "newB", "v8_dump_dir": "v8_cov_v5_newB"}}), encoding="utf-8")
            pub_state = {"published": False}
            orig_rmtree = v8_runner.shutil.rmtree
            try:
                def _boom_rmtree(_p):
                    raise KeyboardInterrupt("simulated SIGINT during old dir GC")

                v8_runner.shutil.rmtree = _boom_rmtree
                with self.assertRaises(KeyboardInterrupt):
                    v8_runner._publish_v8_artifacts_atomically(
                        st_meta,
                        st_cov,
                        batch_v8_dir=dir_new,
                        publish_state=pub_state,
                        out_dir=out_p,
                        run_meta_path=run_meta,
                        cov_json_path=cov_json,
                        lock_path=out_p / ".v5_v8_publish.lock",
                    )
            finally:
                v8_runner.shutil.rmtree = orig_rmtree
            self.assertTrue(pub_state["published"], "published flag MUST flip True right after dual os.replace before old-dir GC")
            self.assertTrue(dir_new.is_dir())
            self.assertEqual(json.loads(run_meta.read_text(encoding="utf-8"))["v8_batch_id"], "newB")

        with tempfile.TemporaryDirectory() as td:
            env = dict(
                os.environ,
                APS_V5_AUDIT_OUT_DIR=td,
                APS_V5_REPO_ROOT=REPO_ROOT,
                APS_V5_NODE_BIN="/nonexistent/node/bin",
                PYTHONDONTWRITEBYTECODE="1",
            )
            proc_bad_node = subprocess.run(
                [sys.executable, "-B", os.path.join(SCRIPT_DIR, "run_v5_v8_cov.py")],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(proc_bad_node.returncode, 0)
            self.assertEqual([f for f in os.listdir(td) if f.startswith("v8_cov_v5_")], [])

        # (6) MAJOR #3: reconcile_tx_reread_and_frontend_v8 preserves BOTH ShiftTypes/shift_type (18) and MachineGroups/machine_group (7) at same callsite
        m4_same_site = {
            "v5_dyn_tx_write_then_reread": {
                "key_matched": [
                    {
                        "write_table": "ShiftTypes",
                        "table": "WorkbenchEntityRefs",
                        "matched_entity_kind": "shift_type",
                        "matched_pk_col": "ShiftTypes.code->WorkbenchEntityRefs.entity_key",
                        "write_file": "data/repositories/resource_repo.py",
                        "write_line": 42,
                        "write_callsite": "data/repositories/resource_repo.py:42:create",
                        "read_file": "data/repositories/workbench_identity_repo.py",
                        "read_line": 18,
                        "read_callsite": "data/repositories/workbench_identity_repo.py:18:find_active",
                        "sample_matched_keys": ["k:S1"],
                        "count": 18,
                    },
                    {
                        "write_table": "MachineGroups",
                        "table": "WorkbenchEntityRefs",
                        "matched_entity_kind": "machine_group",
                        "matched_pk_col": "MachineGroups.code->WorkbenchEntityRefs.entity_key",
                        "write_file": "data/repositories/resource_repo.py",
                        "write_line": 42,
                        "write_callsite": "data/repositories/resource_repo.py:42:create",
                        "read_file": "data/repositories/workbench_identity_repo.py",
                        "read_line": 18,
                        "read_callsite": "data/repositories/workbench_identity_repo.py:18:find_active",
                        "sample_matched_keys": ["k:G1"],
                        "count": 7,
                    },
                ],
                "group_col_reread_cues": [],
                "table_level_unmatched": [],
            }
        }
        rec_res = m5.reconcile_tx_reread_and_frontend_v8(
            {"hits": []},
            {"hits": []},
            m4_same_site,
            {
                "meta": {
                    "truncation_cap_removed": True,
                    "vendor_excluded_from_app_denominator": True,
                    "contracts_passed": 0,
                    "contracts_run": 0,
                },
                "app_modules": [],
                "untouched_app_modules": [],
                "summary": {
                    "covered_app_modules": 0,
                    "total_frontend_app_files_on_disk": 0,
                    "app_module_cov_pct": 0.0,
                    "app_function_cov_pct": 0.0,
                },
            },
            m5.RepoAstIndex(),
        )
        d_minus_s = rec_res["tx_write_then_reread"]["d_minus_s"]
        self.assertEqual(len(d_minus_s), 2, f"Expected both ShiftTypes & MachineGroups preserved, got {d_minus_s}")
        by_wtbl = {(x["write_table"], x["matched_entity_kind"]): x["count"] for x in d_minus_s}
        self.assertEqual(by_wtbl, {("ShiftTypes", "shift_type"): 18, ("MachineGroups", "machine_group"): 7})

        # (7) MINOR #3/#4 + OVER_DEFENSE #5/#6: EP08 factual SQL breakdown, EP18 dynamic CE-6 FAIL, no duplicate _SCHEMA_TRIGGER_TARGETS, required ep_locs
        self.assertFalse(hasattr(m4, "_SCHEMA_TRIGGER_TARGETS"))
        self.assertEqual(
            inspect.signature(m5.generate_20_evidence_packets).parameters["ep_locs"].default,
            inspect.Parameter.empty,
        )
        self.assertEqual(
            inspect.signature(m5._build_dynamic_findings_ledger).parameters["ep_locs"].default,
            inspect.Parameter.empty,
        )
        self.assertIn("report", inspect.signature(dyn_runner._attach_empirical_branch_coverage).parameters)

        with tempfile.TemporaryDirectory() as td:
            orig_pkts = m5.PACKETS_DIR
            m5.PACKETS_DIR = td
            try:
                po_ast = m5._locate_part_operation_repo_subquery_updates()
                ep_locs = m5._locate_shared_ep_positions()
                base_m1 = {"hits": [], "stats": {"select_star_all_json_consumed_excluded_count": 0}}
                base_m2 = {"hits": []}
                # EP16 is a positive control over `WorkbenchTerms.js` frozen-dict hits: the fixture supplies one.
                base_m3_fe = {"hits": [{
                    "rule": "v5_js_frozen_dict_dead_keys",
                    "path": "frontend/workbench/app/WorkbenchTerms.js",
                    "line": 10,
                    "status": "test_snapshot_only",
                }]}
                base_m3_ep = {"zombie_response_fields": [], "param_mismatches": []}
                base_arc = {"items": []}
                m4_empty = {
                    "call_stack_intern": [],
                    "summary": {
                        "same_request_dup_true_cross_callsite_patterns": 0,
                        "cross_snapshot_tear_confirmed_patterns": 0,
                        "cross_snapshot_tear_candidates_patterns": 0,
                    },
                    "v5_dyn_same_request_dup_sql": {"true_same_request_dup": [], "legit_recheck_after_write_or_lock": []},
                    "v5_dyn_n_plus_1_varying_params": {"dml_hotspots": []},
                    "v5_dyn_cross_snapshot_tear": {"confirmed_cross_snapshot_tear": [], "legit_protocol_negative_controls": []},
                    "v5_dyn_tx_write_then_reread": {"key_matched": []},
                    "v5_dyn_eqp": {"list_subquery_full_index_scans": []},
                }
                reg_ce6_fail = [{"id": "CE-6", "passed": False, "evidence": "caught=False, reread_kind=None"}]
                ep06_st = m5._summarize_ep06_status(base_m1, m4_empty, ep_locs)
                idx_fail = m5.generate_20_evidence_packets(
                    base_m1, base_m2, base_m3_fe, base_m3_ep, m4_empty, base_arc, po_ast, ep_locs, reg_ce6_fail, ep06_st,
                    {"baseline_rev": m5._PRE_FIX_BASELINE_REV, "hits": [], "open": [], "verified": [], "verdict_counts": {v: 0 for v in m1.FK_ACCESS_VERDICTS}, "fixed_since_baseline": [], "baseline_gaps_no_longer_fk": []},
                )
                ep08_md = pathlib.Path(next(p for p in idx_fail if p["id"] == "V5_EP08")["file"]).read_text(encoding="utf-8")
                self.assertIn("1 次 `UPDATE`", ep08_md)
                self.assertIn("<=3", ep08_md)
                for tbl_name in ("SideBatches", "OperationCatalog", "SideOperations", "SideResources", "SideResourceDays", "CatalogMachines"):
                    self.assertIn(tbl_name, ep08_md)
                ep18_md = pathlib.Path(next(p for p in idx_fail if p["id"] == "V5_EP18")["file"]).read_text(encoding="utf-8")
                self.assertIn("CE-6 自动化回归验证 FAIL：caught=False, reread_kind=None", ep18_md)
                self.assertNotIn("CE-6 自动化回归验证 PASS", ep18_md)
            finally:
                m5.PACKETS_DIR = orig_pkts

    def test_32_b1_r8_min4_eqp_singleton_tables_excludes_source_revisions(self):
        self.assertTrue(
            common.is_singleton_table_ddl(
                ["id"],
                "CREATE TABLE WideSingleton (id INTEGER PRIMARY KEY CHECK (id = 1), a INT, b INT, c INT, d INT, e INT)",
            )
        )
        self.assertFalse(
            common.is_singleton_table_ddl(
                ["k"],
                "CREATE TABLE NonPkIdCheck (k TEXT PRIMARY KEY, id INTEGER NOT NULL CHECK (id = 1))",
            )
        )
        # Only the constraint form counts: a column merely named `singleton` without a PK `CHECK(... = 1)` is not one.
        self.assertFalse(
            common.is_singleton_table_ddl(
                ["k"],
                "CREATE TABLE NamedOnly (k TEXT PRIMARY KEY, singleton INTEGER NOT NULL)",
            )
        )
        eqp_conn = m4._boot_eqp_memory_db()
        try:
            all_base_tables, singleton_tables = m4._discover_eqp_schema_tables(eqp_conn)
            self.assertIn("WorkbenchSourceRevisions", all_base_tables)
            self.assertNotIn("WorkbenchSourceRevisions", singleton_tables)
            self.assertNotIn("ScheduleVersionSeq", singleton_tables)
            self.assertEqual(
                singleton_tables,
                {"SchemaVersion", "WorkbenchCalendarDefaults", "WorkbenchExecutionLedgerClock"},
            )
            eqp_rows = [
                (int(r[0]), int(r[1]), str(r[3]))
                for r in eqp_conn.execute(
                    "EXPLAIN QUERY PLAN SELECT revision FROM WorkbenchSourceRevisions WHERE revision >= 1"
                ).fetchall()
            ]
            cls = m4._classify_eqp_plan(eqp_rows, all_base_tables, singleton_tables)
            self.assertEqual(cls["base_table_full_scans_no_using"], ["WorkbenchSourceRevisions"])
        finally:
            eqp_conn.close()

    def test_33_ce1_ce2_ce5_select_n1_control_runs_real_detector_on_minimal_sample(self):
        # CE-1 / CE-2 / CE-5 no longer need the live work tree to still contain an N+1: the shared positive control
        # runs the real M2 context / facts / rule on an independent sample (0 hop + 1 hop caught, batched read clean).
        conn, tables, _, _, _ = m1.build_in_memory_schema([])
        conn.close()
        ok, ev = m5._run_select_n1_detector_control({"tables": tables})
        self.assertTrue(ok, ev)
        self.assertIn("('per_row_direct', 'Parts', 0)", ev)
        self.assertIn("('per_row_via_repo', 'Parts', 1)", ev)
        # Teeth: a blinded detector must turn the shared control red.
        orig = m2.run_loop_n_plus_1_analysis
        m2.run_loop_n_plus_1_analysis = lambda facts, changed: ([], [], {})
        try:
            blind_ok, blind_ev = m5._run_select_n1_detector_control({"tables": tables})
        finally:
            m2.run_loop_n_plus_1_analysis = orig
        self.assertFalse(blind_ok, blind_ev)

    def test_34_select_star_negative_controls_bind_by_symbol_and_fail_loud_when_stale(self):
        tables = {spec["table"]: {"json_cols": ["periods_json"]} for spec in m1.SELECT_STAR_NEGATIVE_CONTROLS}
        with self.assertRaises(RuntimeError):
            m1._select_star_negative_controls(tables, [], [], [])
        indirect = [
            {"path": spec["path"], "line": 40 + i, "symbol": spec["symbol"], "table": spec["table"]}
            for i, spec in enumerate(m1.SELECT_STAR_NEGATIVE_CONTROLS)
        ]
        first = m1.SELECT_STAR_NEGATIVE_CONTROLS[0]
        flagged = [{"rule": "v5_select_star_unused_json_cols", "path": first["path"], "line": 40,
                    "symbol": first["symbol"], "table": first["table"]}]
        out = m1._select_star_negative_controls(tables, [], indirect[1:], flagged)
        self.assertEqual([c["source_site"] for c in out], [f"{s['path']}:{40 + i}" for i, s in enumerate(m1.SELECT_STAR_NEGATIVE_CONTROLS)])
        self.assertEqual([c["excluded_from_confirmed_unused"] for c in out], [False, True, True])

    def test_35_m3_detail_whitelist_resolves_starred_tuple_and_section_key_map(self):
        # `_detail` admits `(*_QUERY, *DECISION_FILTER_FIELD_LABELS[section].keys(), "page", "size", "snapshot_ref")`;
        # the static evaluator must resolve the whole tuple, not fall back to the 3 literal keys.
        expr = ast.parse("(*A, *M[s].keys(), 'z')").body[0].value
        env = {"A": {"a1", "a2"}, "M": {"x": {"k1": None}, "y": {"k2": None}}}
        self.assertEqual(m3_ep.eval_static_str_collection(expr, env, {"s": "x"}), {"a1", "a2", "k1", "z"})
        from core.models.workbench_terms import DECISION_FILTER_FIELD_LABELS
        from web.routes.workbench import run_decision

        cache = m3_ep.PythonFileCache()
        for section in ("batches", "operations"):
            res = m3_ep.extract_backend_route_params(
                cache, {"view_file": "web/routes/workbench/run_decision.py", "view_func": f"run_decision_{section}"}
            )
            self.assertTrue(res["strict_allowed"])
            self.assertEqual(
                set(res["query_params"]),
                set(run_decision._QUERY) | set(DECISION_FILTER_FIELD_LABELS[section]) | {"page", "size", "snapshot_ref"},
            )

    def test_36_m1_fk_access_path_verdicts_and_isolated_partial_index_witness(self):
        conn, tables, _, _, _ = m1.build_in_memory_schema([])
        try:
            def fk_of(child, cols):
                return next(fk for fk in tables[child]["foreign_keys"] if fk["from_cols"] == cols)

            def verify(child, cols, **kw):
                fk = fk_of(child, cols)
                return m1._verify_fk_access_paths(conn, tables, child, cols, fk["ref_table"], fk["to_cols"], **kw)

            # Composite FK whose parent DELETE check already SEARCHes an existing single-column index: no new index.
            served = verify("PartOperations", ["part_no", "ext_group_id"], parent_delete=True, parent_update=False, reader_sqls=[])
            self.assertEqual(served["verdict"], "existing_indexes_serve_access_paths")
            self.assertFalse(served["needs_new_index"])
            self.assertEqual(
                verify("WorkbenchTrialRows", ["operation_ref"], parent_delete=False, parent_update=False, reader_sqls=[])["verdict"],
                "no_access_path",
            )
            # Teeth: with the declared machine_id index(es) dropped, the Machines DELETE FK check scans BatchOperations
            # and the probe prefix index turns that SCAN into a SEARCH.
            declared = [
                idx["name"] for idx in tables["BatchOperations"]["indexes"]
                if idx["cols"][:1] == ["machine_id"] and not idx["partial"]
            ]
            self.assertTrue(declared)
            for name in declared:
                conn.execute(f'DROP INDEX "{name}"')
            needs = verify("BatchOperations", ["machine_id"], parent_delete=True, parent_update=False, reader_sqls=[])
            self.assertEqual(needs["verdict"], "new_index_removes_child_scan")
            self.assertTrue(needs["statements"][0]["scan_removed_by_probe_index"])
        finally:
            conn.close()

        # Partial-index witness: the declared regular index is isolated on the copy, and the real read uses it.
        rel = "data/repositories/workbench_calibration_adoption_repo.py"
        tree, lines = common.parse_with_parents(rel)
        resolved = [
            (f"{rel}:{site['line']}", site["symbol"], m1._normalize_safe_non_predicate_slots(raw)[0])
            for site in m1._collect_sql_sites_in_file(rel, tree, lines)
            for raw, _cond in site["raw_variants"]
        ]
        check = m1._run_partial_fk_index_eqp_self_check(tables, resolved)
        self.assertTrue(check["isolated_declared_indexes"])
        self.assertFalse(check["partial_where_is_not_null_accepted"])
        self.assertTrue(check["partial_eqp"]["lookup_has_scan"], check["partial_eqp"])
        self.assertTrue(check["regular_index_usable"], check["regular_eqp"])
        self.assertTrue(check["declared_index_real_read"]["uses_declared_index"], check["declared_index_real_read"])
        with self.assertRaises(RuntimeError):
            m1._run_partial_fk_index_eqp_self_check(tables, [])

    def test_37_m5_fk_status_splits_baseline_gaps_into_indexed_and_gone(self):
        baseline = m5._fk_child_index_gaps_at_rev(m5._PRE_FIX_BASELINE_REV)
        self.assertIn(("BatchOperations", ("machine_id",)), baseline)
        self.assertIn(("PartOperations", ("op_type_id",)), baseline)
        fake_tables = {
            "BatchOperations": {"foreign_keys": [{"from_cols": ["machine_id"]}], "indexes": [{"name": "idx_x", "cols": ["machine_id"]}]},
        }
        open_hit = {
            "rule": "v5_fk_missing_child_index", "child_table": "WorkbenchTrialRows", "child_cols": ["operation_ref"],
            "access_paths": {"verdict": "new_index_removes_child_scan", "needs_new_index": True},
        }
        verdicts = {v: int(v == "new_index_removes_child_scan") for v in m1.FK_ACCESS_VERDICTS}
        st = m5._summarize_fk_index_status({
            "hits": [open_hit],
            "tables": fake_tables,
            "schema_gates": {"fk_missing_child_index": {"missing_by_access_verdict": verdicts}},
        })
        self.assertEqual(set(m5.FK_ACCESS_VERDICT_LABELS), set(m1.FK_ACCESS_VERDICTS))
        self.assertEqual(st["open"], [open_hit])
        self.assertEqual(st["verified"], [])
        self.assertIn({"child_table": "BatchOperations", "child_cols": ["machine_id"], "indexes": ["idx_x"]}, st["fixed_since_baseline"])
        self.assertIn("PartOperations(op_type_id)", st["baseline_gaps_no_longer_fk"])
        self.assertNotIn("WorkbenchTrialRows(operation_ref)", st["baseline_gaps_no_longer_fk"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
