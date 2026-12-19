"""Differential equivalence tests for slim _DigestProjection and chunked blake2b condition digests."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_decision_history import admit_history_query
from core.models.workbench_run_receipt import FailedReceipt
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import decode_capture_row
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history.reading import HistoryReader
from core.services.workbench.history_entries import conditions as condition_module
from core.services.workbench.history_entries.catalog import read_history_snapshot_context
from core.services.workbench.history_entries.conditions import (
    _DIGEST_CHUNK_SIZE,
    _MISSING,
    _condition_token,
    _DigestProjection,
    _iter_digest_json_chunks,
    _Projection,
    extract_entry_condition_digests,
    production_conditions,
    projection_condition_digest,
    saved_objective,
)
from core.services.workbench.history_entries.conditions_source import ConditionSource, window_dependent_outside
from core.services.workbench.history_entries.metric_window import history_window_bounds
from core.services.workbench.run.terminal import prepare_terminal_without_results, record_terminal_without_results
from core.shared.local_datetime import LocalWindow
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests.workbench.decision_history_support import four_source_case
from tests.workbench.run_jobs_support import service as run_job_service


def _stub_source() -> Any:
    return SimpleNamespace(kind="run", ref="r" * 48)


def _reference_projection_bytes_and_digest(projection: _Projection) -> Tuple[Optional[bytes], Optional[str]]:
    """Reference implementation matching the legacy full _Projection + single-shot canonical_json path."""
    if any(not fam[0] for fam in projection.families.values()):
        return None, None
    items: List[Any] = []
    for (category, entity, field), row in sorted(projection.rows.items()):
        known, clean_value, present = row[0], row[1], row[2]
        if not known:
            return None, None
        items.append([category, entity, field, present, _condition_token(clean_value)])
    for (category, group), facts in sorted(projection.facts.items()):
        if not all(row[0] for fact in facts for row in fact.rows.values()):
            return None, None
        items.append([category, group, sorted(fact.token for fact in facts)])
    raw = canonical_json(items).encode("utf-8")
    return raw, hashlib.blake2b(raw, digest_size=16).hexdigest()


def _reference_extract_digests(packet: Any, window: LocalWindow) -> Tuple[Any, Optional[str], Optional[str], Optional[bytes], Optional[bytes]]:
    """Reference extraction using only legacy full _Projection and single-shot canonical_json."""
    source = ConditionSource(packet)
    baseline, resources, known = production_conditions(source)
    static_bytes, static_digest = _reference_projection_bytes_and_digest(baseline)
    refs = {resource["ref"] for resource in resources}
    if window_dependent_outside(source, refs):
        return saved_objective(packet), static_digest, None, static_bytes, None
    window_proj = _Projection(source)
    if source.available:
        condition_module._calendar(window_proj, resources, known, window)
        condition_module._outside_facts(window_proj, refs, frozenset())
    win_bytes, win_digest = _reference_projection_bytes_and_digest(window_proj)
    return saved_objective(packet), static_digest, win_digest, static_bytes, win_bytes


def _apply_both(fn) -> Tuple[_Projection, _DigestProjection]:
    source = _stub_source()
    full, slim = _Projection(source), _DigestProjection(source)
    fn(full)
    fn(slim)
    return full, slim


@pytest.mark.parametrize(
    ("row_count", "fact_group_count"),
    [
        (0, 0),
        (1, 0),
        (0, 1),
        (_DIGEST_CHUNK_SIZE - 1, 0),
        (_DIGEST_CHUNK_SIZE, 0),
        (_DIGEST_CHUNK_SIZE + 1, 0),
        (_DIGEST_CHUNK_SIZE * 2, 0),
        (_DIGEST_CHUNK_SIZE * 2 + 1, 0),
        (_DIGEST_CHUNK_SIZE - 2, 5),
        (_DIGEST_CHUNK_SIZE, 1),
    ],
)
def test_chunked_json_bytes_and_digest_match_reference_across_boundaries(row_count: int, fact_group_count: int):
    def populate(proj: Any) -> None:
        proj.declare("scope", "scope_family", "tables.Batches", True)
        for idx in range(row_count):
            # Insert in reverse key order to verify canonical sorting across chunk boundaries.
            key_idx = row_count - 1 - idx
            value: Any = f'值-{key_idx}-"引号"\\斜杠\n换行\t中文' if key_idx in (0, _DIGEST_CHUNK_SIZE - 1, _DIGEST_CHUNK_SIZE) else key_idx
            proj.add("scope", f"entity_{key_idx:04d}", "标签", "field", value, "path", "scope_family")
        for g_idx in range(fact_group_count):
            group = f"op_{fact_group_count - 1 - g_idx:03d}:reports"
            values = {
                "actual_start": f"2026-09-10T08:{g_idx:02d}:00",
                "actual_end": None,
                "actual_machine_ref": f"M-{g_idx}",
                "completed_quantity": g_idx + 1,
            }
            paths = {k: f"reports[0].{k}" for k in values}
            proj.fact("execution_baseline", group, "工序", values, paths, f"rep-{g_idx}", nullable=("actual_end",))

    full, slim = _apply_both(populate)
    ref_bytes, ref_digest = _reference_projection_bytes_and_digest(full)
    assert ref_bytes is not None and ref_digest is not None

    slim_chunks = list(_iter_digest_json_chunks(slim))
    total_items = row_count + fact_group_count
    if total_items == 0:
        assert slim_chunks == [b"[]"]
    elif total_items > _DIGEST_CHUNK_SIZE:
        assert b"," in slim_chunks

    assert b"".join(slim_chunks) == ref_bytes
    assert projection_condition_digest(slim) == ref_digest


def test_escaping_special_tokens_and_present_false_match_reference():
    special_values = [
        ("zh_escape", '中文"双引号"\\反斜杠/\n\r\t\x08\x0c[]{},:'),
        ("zero_int", 0),
        ("zero_float", 0.0),
        ("one_int", 1),
        ("one_float", 1.0),
        ("frac_float", 1.25),
        ("bool_false", False),
        ("bool_true", True),
        ("empty_str", ""),
        ("nested", {"乙": [1, True, None, "甲"], "a": (0, False)}),
    ]

    def populate(proj: Any) -> None:
        proj.declare("batch", "mixed", "tables.Batches", True)
        for field, val in special_values:
            proj.add("batch", "B1", "批次", field, val, "p", "mixed", nullable=True)
        proj.add("batch", "B1", "批次", "null_known", None, "p", "mixed", nullable=True, present=True)
        proj.add("batch", "B1", "批次", "absent_known", None, None, "mixed", nullable=False, present=False)
        proj.add("batch", "B1", "批次", "absent_with_val", "kept", None, "mixed", nullable=False, present=False)
        proj.fields(
            "batch",
            "B2",
            "批次2",
            {"qty": 0, "due_date": None, "note": "含,逗号[括号]"},
            ("qty", "due_date", "note"),
            "batches.B2",
            "mixed",
            nullable=("due_date",),
        )

    full, slim = _apply_both(populate)
    ref_bytes, ref_digest = _reference_projection_bytes_and_digest(full)
    assert ref_bytes is not None and ref_digest is not None
    assert b"".join(_iter_digest_json_chunks(slim)) == ref_bytes
    assert projection_condition_digest(slim) == ref_digest

    # present=False vs present=True on the same value must produce different digests.
    full_present, slim_present = _apply_both(
        lambda p: p.add("scope", "e1", "l", "f", "v", "p", "fam", present=True)
    )
    full_absent, slim_absent = _apply_both(
        lambda p: p.add("scope", "e1", "l", "f", "v", "p", "fam", present=False)
    )
    assert projection_condition_digest(slim_present) == _reference_projection_bytes_and_digest(full_present)[1]
    assert projection_condition_digest(slim_absent) == _reference_projection_bytes_and_digest(full_absent)[1]
    assert projection_condition_digest(slim_present) != projection_condition_digest(slim_absent)

    # Pin a small legacy canonical JSON byte literal (num_int, bool, null, present=False)
    # independently of _condition_token and canonical_json to catch synchronized drift.
    golden_proj = _DigestProjection(_stub_source())
    golden_proj.declare("scope", "fam", "p", True)
    golden_proj.add("scope", "e1", "l", "flag", False, "p", "fam")
    golden_proj.add("scope", "e1", "l", "opt", None, None, "fam", present=False)
    golden_proj.add("scope", "e1", "l", "qty", 10, "p", "fam")
    expected_golden_bytes = (
        b'[["scope","e1","flag",true,["bool",false]],'
        b'["scope","e1","opt",false,["null"]],'
        b'["scope","e1","qty",true,["num_int","10"]]]'
    )
    assert b"".join(_iter_digest_json_chunks(golden_proj)) == expected_golden_bytes
    assert projection_condition_digest(golden_proj) == hashlib.blake2b(expected_golden_bytes, digest_size=16).hexdigest()

    # _MISSING with present=False must stay unknown (returns None).
    full_miss, slim_miss = _apply_both(
        lambda p: p.add("scope", "e1", "l", "f", _MISSING, None, "fam", nullable=False, present=False)
    )
    assert _reference_projection_bytes_and_digest(full_miss) == (None, None)
    assert projection_condition_digest(slim_miss) is None


def test_last_write_wins_knownness_flips_and_unknown_family_availability():
    # 1. Row unknown -> overwritten by known => known digest, NOT prematurely shorted to None.
    full_recovered, slim_recovered = _apply_both(
        lambda p: (
            p.declare("scope", "fam", "p", True),
            p.add("scope", "e1", "l", "f", _MISSING, "p", "fam"),
            p.add("scope", "e1", "l", "f", 42, "p", "fam"),
        )
    )
    ref_bytes, ref_digest = _reference_projection_bytes_and_digest(full_recovered)
    assert ref_bytes is not None and ref_digest is not None
    assert b"".join(_iter_digest_json_chunks(slim_recovered)) == ref_bytes
    assert projection_condition_digest(slim_recovered) == ref_digest

    # 2. Row known -> overwritten by unknown (None with nullable=False) => None.
    full_broken, slim_broken = _apply_both(
        lambda p: (
            p.declare("scope", "fam", "p", True),
            p.add("scope", "e1", "l", "f", 42, "p", "fam"),
            p.add("scope", "e1", "l", "f", None, "p", "fam", nullable=False),
        )
    )
    assert _reference_projection_bytes_and_digest(full_broken) == (None, None)
    assert projection_condition_digest(slim_broken) is None

    # 3. Unknown family writes rows[category, family, "availability"] = (False, None, True);
    # re-declaring family True alone leaves availability row unknown => MUST return None.
    full_fam_only, slim_fam_only = _apply_both(
        lambda p: (
            p.declare("calendar_downtime", "cal_fam", "tables", False),
            p.declare("calendar_downtime", "cal_fam", "tables", True),
        )
    )
    assert _reference_projection_bytes_and_digest(full_fam_only) == (None, None)
    assert projection_condition_digest(slim_fam_only) is None

    # 4. Overwriting BOTH family declaration AND availability row makes it known => matches reference.
    full_fam_fixed, slim_fam_fixed = _apply_both(
        lambda p: (
            p.declare("calendar_downtime", "cal_fam", "tables", False),
            p.declare("calendar_downtime", "cal_fam", "tables", True),
            p.add("calendar_downtime", "cal_fam", "保存资料", "availability", True, "tables", "cal_fam"),
        )
    )
    ref_fixed_bytes, ref_fixed_digest = _reference_projection_bytes_and_digest(full_fam_fixed)
    assert ref_fixed_bytes is not None and ref_fixed_digest is not None
    assert b"".join(_iter_digest_json_chunks(slim_fam_fixed)) == ref_fixed_bytes
    assert projection_condition_digest(slim_fam_fixed) == ref_fixed_digest

    # 5. Known family overwritten by unknown family => None.
    full_fam_lost, slim_fam_lost = _apply_both(
        lambda p: (
            p.declare("scope", "fam", "p", True),
            p.add("scope", "e1", "l", "f", 1, "p", "fam"),
            p.declare("scope", "fam", "p", False),
        )
    )
    assert _reference_projection_bytes_and_digest(full_fam_lost) == (None, None)
    assert projection_condition_digest(slim_fam_lost) is None


def test_duplicate_report_facts_multiplicity_order_independence_and_unknown_fact():
    report_a = {
        "actual_start": "2026-09-10T08:00:00",
        "actual_end": "2026-09-10T09:00:00",
        "actual_machine_ref": "M1",
        "actual_operator_ref": "O1",
        "completed_quantity": 5,
        "effective_processing_hours": 1.0,
    }
    report_b = {
        "actual_start": "2026-09-10T10:00:00",
        "actual_end": None,
        "actual_machine_ref": "M1",
        "actual_operator_ref": None,
        "completed_quantity": 2,
        "effective_processing_hours": None,
    }
    paths = {k: f"r.{k}" for k in report_a}
    nullable = ("actual_end", "actual_machine_ref", "actual_operator_ref", "effective_processing_hours")

    full_1, slim_1 = _apply_both(
        lambda p: p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-1", nullable=nullable)
    )
    full_2, slim_2 = _apply_both(
        lambda p: (
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-1", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-2", nullable=nullable),
        )
    )
    full_ab, slim_ab = _apply_both(
        lambda p: (
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-1", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", report_b, paths, "rep-2", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-3", nullable=nullable),
        )
    )
    full_ba, slim_ba = _apply_both(
        lambda p: (
            p.fact("execution_baseline", "op1:reports", "OP1", report_b, paths, "rep-9", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-8", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-7", nullable=nullable),
        )
    )

    for full, slim in ((full_1, slim_1), (full_2, slim_2), (full_ab, slim_ab), (full_ba, slim_ba)):
        ref_bytes, ref_digest = _reference_projection_bytes_and_digest(full)
        assert ref_bytes is not None and ref_digest is not None
        assert b"".join(_iter_digest_json_chunks(slim)) == ref_bytes
        assert projection_condition_digest(slim) == ref_digest

    # Duplicate report multiplicity must change digest; insertion order must not.
    assert projection_condition_digest(slim_1) != projection_condition_digest(slim_2)
    assert projection_condition_digest(slim_ab) == projection_condition_digest(slim_ba)

    # Unknown non-nullable field in a fact forces digest to None.
    unknown_report = {**report_a, "completed_quantity": None}
    full_unk, slim_unk = _apply_both(
        lambda p: (
            p.fact("execution_baseline", "op1:reports", "OP1", report_a, paths, "rep-1", nullable=nullable),
            p.fact("execution_baseline", "op1:reports", "OP1", unknown_report, paths, "rep-2", nullable=nullable),
        )
    )
    assert _reference_projection_bytes_and_digest(full_unk) == (None, None)
    assert projection_condition_digest(slim_unk) is None


def test_four_write_entries_match_reference(tmp_path):
    """End-to-end differential check across all four real history write entry points:
    1. Successful run completion (result_preparation.py)
    2. Failed & interrupted runs (terminal.py)
    3. Candidate formal adoption (candidate_adoption.py)
    4. Trial formal adoption (trial/adoption.py)
    """
    with four_source_case(tmp_path) as case:
        repo = WorkbenchRunRepository(case.conn)
        terminal_refs = {}
        for state in ("failed", "interrupted"):
            accepted = case.accept(new_ref())
            run_ref = accepted["run_ref"]
            when = datetime.fromisoformat(run_job_service(case.conn).get(run_ref)["accepted_at"])
            result = FailedReceipt(
                state,
                {"code": "digest_eq_" + state, "message": "差分测试保存的 " + state + " 终态。"},
                None,
            )
            started_at = (when + timedelta(seconds=1)).isoformat(timespec="microseconds")
            row = repo.get(run_ref)
            capture = decode_capture_row(run_ref, row)
            failed = prepare_terminal_without_results(
                {**row, "started_at": started_at},
                capture,
                admit_generation_facts(capture),
                result,
                (when + timedelta(seconds=2)).isoformat(timespec="microseconds"),
            )
            with TransactionManager(case.conn).transaction(begin_immediate=True):
                repo.claim(run_ref, new_ref(), started_at)
                record_terminal_without_results(case.conn, failed)
            terminal_refs[state] = run_ref

        refs = case.history_refs
        entry_refs = [
            "run:" + refs["run_ref"],
            "run:" + terminal_refs["failed"],
            "run:" + terminal_refs["interrupted"],
            "adoption:" + refs["candidate_receipt_ref"],
            "adoption:" + refs["trial_receipt_ref"],
            "run:" + refs["second_run_ref"],
            "adoption:" + refs["second_candidate_receipt_ref"],
        ]

        persisted_rows = {
            row["entry_ref"]: dict(row)
            for row in case.conn.execute(
                "SELECT entry_ref, source_kind, objective_json, static_condition_digest, default_7d_calendar_digest "
                "FROM WorkbenchHistoryEntries"
            ).fetchall()
        }
        assert len(entry_refs) == 7
        assert set(entry_refs) <= set(persisted_rows)

        with TransactionManager(case.conn).transaction(), candidate_read_snapshot(case.conn):
            _, _, anchors = read_history_snapshot_context(
                case.conn, admit_history_query({}, strict_json=True)[0], entry_refs
            )
            reader = HistoryReader(case.conn, common_window=None)
            packets = {entry_ref: reader.read(anchors[entry_ref]) for entry_ref in entry_refs}

        assert len(packets) == 7
        for entry_ref in entry_refs:
            packet = packets[entry_ref]
            window = history_window_bounds(packet)
            ref_obj, ref_static, ref_cal, ref_static_bytes, ref_cal_bytes = _reference_extract_digests(packet, window)
            actual_obj, actual_static, actual_cal = extract_entry_condition_digests(packet, window)
            db_row = persisted_rows[entry_ref]

            assert actual_obj == ref_obj
            assert canonical_json(actual_obj) == db_row["objective_json"]
            assert actual_static is not None
            assert actual_static == ref_static == db_row["static_condition_digest"]
            assert actual_cal is not None
            assert actual_cal == ref_cal == db_row["default_7d_calendar_digest"]

            # Directly verify byte-for-byte streamed JSON equivalence on real archives too.
            source = ConditionSource(packet)
            slim_static = _DigestProjection(source)
            resources, known = condition_module._project_production_conditions(slim_static)
            slim_static_bytes = b"".join(_iter_digest_json_chunks(slim_static))
            assert slim_static_bytes == ref_static_bytes
            slim_win = _DigestProjection(source)
            condition_module._project_window_conditions(slim_win, resources, known, window, frozenset())
            assert b"".join(_iter_digest_json_chunks(slim_win)) == ref_cal_bytes

            # Pin real _execution condition items (str, num_int, bool) on the primary run entry
            # so synchronized omissions in shared enumeration or _condition_token cannot pass silently.
            if entry_ref == "run:" + refs["run_ref"]:
                assert len(source.scope_operation_refs) == 1
                [op_ref] = list(source.scope_operation_refs)
                op_ref_bytes = op_ref.encode("ascii")
                for expected_item in (
                    b'["execution_baseline","' + op_ref_bytes + b'","execution_state",true,["str","unreported"]]',
                    b'["execution_baseline","' + op_ref_bytes + b'","known_completed_quantity",true,["num_int","0"]]',
                    b'["execution_baseline","' + op_ref_bytes + b'","quantity_complete",true,["bool",false]]',
                    b'["execution_baseline","' + op_ref_bytes + b'","records_complete",true,["bool",false]]',
                    b'["scope","planning","ready_check",true,["bool",true]]',
                ):
                    assert expected_item in slim_static_bytes
