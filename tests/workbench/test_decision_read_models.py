"""Saved projections retain exact permanent memberships and archive failures."""

from datetime import datetime
from typing import Any

from core.services.workbench.facts.decision_read_models import Memberships, analysis_arrangements
from core.shared.strict_json import canonical_json
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401


def test_known_memberships_restore_completion_metrics_and_preparation_roles_once():
    operations = ["a" * 48, "b" * 48, "c" * 48]
    batches = ["d" * 48, "e" * 48]
    decoder = Memberships({"operation_refs": operations, "batch_refs": batches,
        "operation_sets": [[2, 0], [], [1]], "batch_sets": [[1, 0], []]})
    members = lambda kind, index: {"membership_kind": kind, "membership_index": index}
    saved = {"completion": {"unplanned_operation_refs": members("operation", 0),
                            "complete_batch_refs": members("batch", 0), "state": "partial"},
        "metrics": {"required": {"covered_operation_refs": members("operation", 0), "unknown_count": 2},
                    "due": {"covered_batch_refs": members("batch", 1)}},
        "preparation": {"coverage": {"new_schedule": members("operation", 0), "unknown": members("operation", 2)}}}
    original = canonical_json(saved)
    restored = decoder.expand(saved)
    assert restored["completion"] == {"unplanned_operation_refs": [operations[2], operations[0]],
        "complete_batch_refs": [batches[1], batches[0]], "state": "partial"}
    assert restored["metrics"]["required"] == {"covered_operation_refs": [operations[2], operations[0]], "unknown_count": 2}
    assert restored["metrics"]["due"]["covered_batch_refs"] == []
    assert restored["preparation"]["coverage"] == {"new_schedule": [operations[2], operations[0]], "unknown": [operations[1]]}
    assert decoder.refs(members("operation", 0), "operation") is decoder.refs(members("operation", 0), "operation")
    assert canonical_json(saved) == original


def test_core_and_catalog_expand_only_their_consumed_saved_fields():
    from core.services.workbench.run.decision import _core_candidates
    from core.services.workbench.run.decision_source import DecisionSource

    class TrackedMemberships(Memberships):
        def __init__(self, value):
            super().__init__(value)
            self.expanded = 0

        def refs(self, value, kind):
            refs = super().refs(value, kind)
            self.expanded += len(refs)
            return refs

    candidate_ref = "c" * 48
    source = DecisionSource.__new__(DecisionSource)
    source.rows = [{"candidate_ref": candidate_ref}]
    source.memberships = TrackedMemberships({"operation_refs": ["a" * 48], "batch_refs": [],
        "operation_sets": [[0]], "batch_sets": []})
    eval_payload = {"due": {"scoring_scope": {"scheduled_operation_count": 1, "complete_batch_count": 0}}}
    source._candidate_models = {candidate_ref: {"summary": {"candidate_ref": candidate_ref, "metrics": {},
        "evaluations": eval_payload,
        "catalog": {"candidate_ref": candidate_ref, "label": "saved", "evaluations": eval_payload}, "run_ref": "b" * 48,
        "scheduled_operation_refs": {"membership_kind": "operation", "membership_index": 0}, "resource_views": {}}}}
    assert _core_candidates(source) == [{"candidate_ref": candidate_ref, "metrics": {}, "evaluations": eval_payload}]
    assert _core_candidates(source, include_evaluations=False) == [{"candidate_ref": candidate_ref, "metrics": {}}]
    assert source.saved_candidate_catalog(candidate_ref, fields=("candidate_ref", "label")) == {
        "candidate_ref": candidate_ref, "label": "saved"}
    assert source.memberships.expanded == 0
    assert source.scheduled_refs(candidate_ref) == {"a" * 48}
    assert source.memberships.expanded == 1


def test_analysis_arrangements_keep_each_sources_resource_label():
    from types import SimpleNamespace

    from core.services.workbench.facts.decision_read_model import _arrangements
    from core.services.workbench.run.decision_source import DecisionSource

    supplier_ref, machine_ref, operator_ref = "d" * 48, "5" * 48, "6" * 48
    base = {"row_ref": "a" * 48, "operation_ref": "b" * 48, "batch_ref": "c" * 48,
        "batch_label": "B1", "process_label": "委外", "process_type_ref": None, "process_type_label": None,
        "start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "source": "external",
        "locked": False, "data_gaps": [], "machine": None, "operator": None,
        "supplier": {"ref": supplier_ref, "label": "来源一名称"}, "occupied_segments": []}
    second = {**base, "row_ref": "e" * 48, "operation_ref": "3" * 48, "supplier": {"ref": supplier_ref, "label": "来源二名称"}}
    # 零工时工序选好了设备和人员，只是不占时间。
    point = {**base, "row_ref": "f" * 48, "operation_ref": "4" * 48, "source": "internal",
        "machine": {"ref": machine_ref, "label": "车床"}, "operator": {"ref": operator_ref, "label": "操作工"}, "supplier": None,
        "end": base["start"], "event_kind": "point", "occupies_resources": False}
    original = [base, second, point]
    saved = _arrangements(original, {})
    rows, intervals, actual = analysis_arrangements(saved)
    assert rows == original and actual == {}
    assert intervals == {row["row_ref"]: (datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])) for row in original}
    assert saved["resource_values"] == [
        {"kind": "supplier", "ref": supplier_ref, "label": "来源一名称"},
        {"kind": "supplier", "ref": supplier_ref, "label": "来源二名称"},
        {"kind": "machine", "ref": machine_ref, "label": "车床"},
        {"kind": "operator", "ref": operator_ref, "label": "操作工"}]

    expansion_calls, loaded_fields = [], []

    class TrackedMemberships(Memberships):
        def expand(self, value, **kwargs):
            expansion_calls.append(value)
            return super().expand(value, **kwargs)

    candidate_ref, run_ref = "1" * 48, "2" * 48
    op_refs = [row["operation_ref"] for row in original]
    source: Any = DecisionSource.__new__(DecisionSource)
    source.run = {"run_ref": run_ref}
    source.comparison_mode, source.reference_ref = "candidates", candidate_ref
    source._candidate_models, source._analysis, source._task_intervals = {candidate_ref: {}}, {}, {}
    source._actual_occupancy_cache, source._resource_occupancy = {}, {}
    source.memberships = TrackedMemberships({"operation_refs": op_refs, "batch_refs": [base["batch_ref"]],
                                            "operation_sets": [[0, 1, 2]], "batch_sets": [[0]]})

    def read_model(key, fields):
        loaded_fields.append((key, fields))
        return {"run_ref": run_ref, "arrangements_json": canonical_json(saved)}

    source.repo = SimpleNamespace(candidate_read_model=read_model)
    tasks = source.analysis_tasks("reference")
    assert tasks == original and source.analysis_tasks(candidate_ref) is tasks
    assert expansion_calls == [] and loaded_fields == [(candidate_ref, ("arrangements",))]
    # One decode serves the rows and their intervals; no second read or parse.
    assert source.task_intervals("reference") == intervals and len(loaded_fields) == 1
    raw = source._saved_projection(candidate_ref, "arrangements")
    assert raw is source._candidate_models[candidate_ref]["arrangements"]
    assert tasks[0] is not raw["rows"][0]
    assert tasks[0]["data_gaps"] is raw["rows"][0][-1]
    public = source.saved_projection("reference", "arrangements")
    assert public == saved and public is not raw and expansion_calls[0] is raw
    assert public["rows"][0][-1] is not tasks[0]["data_gaps"]
    assert loaded_fields == [(candidate_ref, ("arrangements",))] and canonical_json(raw) == canonical_json(saved)
    source._candidate_models[candidate_ref]["preparation"] = {"coverage": {
        "new_schedule": {"membership_kind": "operation", "membership_index": 0}}}
    assert source.saved_projection("reference", "preparation") == {"coverage": {"new_schedule": op_refs}}


def test_metric_delta_reports_reason_only_when_base_coverage_matches():
    from core.services.workbench.facts.decision_metrics import metric_definitions, metric_delta

    defs = {row["key"]: row for row in metric_definitions()}
    base_delivery = {
        "value": 1,
        "total_count": 2,
        "covered_batch_refs": ["b1", "b2"],
        "closed_out_batch_refs": [],
    }
    basis_changed = metric_delta(defs["overdue_count"], base_delivery, base_delivery, delivery_comparable=False)
    assert basis_changed["state"] == "different_coverage"
    assert basis_changed["reason"] == {"code": "delivery_basis_changed", "message": "交付依据或实绩时间不同"}

    different_batches = metric_delta(
        defs["overdue_count"],
        {**base_delivery, "covered_batch_refs": ["b1"]},
        base_delivery,
        delivery_comparable=False,
    )
    assert different_batches["state"] == "different_coverage"
    assert "reason" not in different_batches

    makespan = {"value": 4.0, "total_count": 1}
    scope_changed = metric_delta(defs["makespan_hours"], makespan, makespan, work_scope_comparable=False)
    assert scope_changed["state"] == "different_coverage"
    assert scope_changed["reason"] == {"code": "work_scope_changed", "message": "比较的工序范围不同"}


def test_decision_completion_reuses_common_and_delivery_comparable_caches():
    from types import SimpleNamespace

    from core.services.workbench.run.decision_completion import DecisionCompletion

    calls = []
    planned = {
        "batch_ref": "b1",
        "schedule_complete": True,
        "delivery_source": "planned",
        "due_state": "specified",
        "risk": "on_time",
        "is_overdue": False,
        "delay_hours": 0.0,
        "planned_finish": "2026-09-09T10:00:00",
        "completion_state": "complete",
    }
    actual = {**planned, "delivery_source": "completed_actual"}

    class FakeSource:
        baseline = {"state": "available"}

        @staticmethod
        def computation_key(key):
            return key

        @staticmethod
        def delivery(key):
            calls.append(key)
            return [planned] if key == "reference" else [actual]

    completion = DecisionCompletion(SimpleNamespace(baseline=FakeSource.baseline,
                                                    computation_key=FakeSource.computation_key,
                                                    delivery=FakeSource.delivery))
    first = completion.common("cand-1")
    second = completion.common("cand-1")
    assert first is second
    assert first["comparable"] is False
    assert first["covered_batch_refs"] == {"before": ["b1"], "after": ["b1"]}
    assert completion.delivery_comparable("cand-1") is False
    assert completion.delivery_comparable("cand-1") is False
    assert completion.delivery_comparable("reference") is True
    assert calls == ["reference", "cand-1"]


def test_actual_occupancies_roundtrip_expand_and_reject_corrupt():
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.facts.decision_read_model import _arrangements
    from core.services.workbench.facts.decision_read_models import expand_resource_tasks
    from core.services.workbench.facts.resource_intervals import (
        ResourceIntervals,
        format_conflict_spans,
        occupancy_key,
        sweep_conflict_spans,
    )
    from core.services.workbench.facts.resource_pressure import pressure_summary

    m1, m2 = {"ref": "1" * 48, "label": "M1"}, {"ref": "2" * 48, "label": "M2"}
    o1, o2 = {"ref": "3" * 48, "label": "O1"}, {"ref": "4" * 48, "label": "O2"}
    multi_row = {
        "row_ref": "a" * 48, "operation_ref": "b" * 48, "batch_ref": "c" * 48,
        "batch_label": "B1", "process_label": "车削", "process_type_ref": None, "process_type_label": None,
        "start": "2026-10-15T08:00:00", "end": "2026-10-15T11:00:00", "source": "internal",
        "locked": True, "data_gaps": [], "machine": m1, "operator": o1, "supplier": None,
    }
    single_row = {
        **multi_row, "row_ref": "d" * 48, "operation_ref": "e" * 48,
        "start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "machine": m2, "operator": o1,
    }
    point_row = {
        **multi_row, "row_ref": "f" * 48, "operation_ref": "9" * 48,
        "start": "2026-10-15T12:00:00", "end": "2026-10-15T12:00:00",
        "event_kind": "point", "occupies_resources": False,
    }
    actual_map = {
        multi_row["row_ref"]: (
            (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9), m1, o1),
            (datetime(2026, 10, 15, 10), datetime(2026, 10, 15, 11), m2, o2),
        ),
        single_row["row_ref"]: (
            (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9), m2, o1),
        ),
        point_row["row_ref"]: (),
    }
    saved = _arrangements([multi_row, single_row, point_row], actual_map)
    rows, intervals, decoded_actual = analysis_arrangements(saved)
    assert decoded_actual == actual_map
    # Each restored row carries its actual report segments as the projected task does, in saved order.
    assert [row["occupied_segments"] for row in rows] == [
        [{"start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "machine": m1, "operator": o1},
         {"start": "2026-10-15T10:00:00", "end": "2026-10-15T11:00:00", "machine": m2, "operator": o2}],
        [{"start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "machine": m2, "operator": o1}],
        [],
    ]
    # A capacity placeholder without an actual resource still counts capacity as a whole row (segment_index None)
    # and is no occupied segment.
    placeholder = {**multi_row, "row_ref": "5" * 48, "operation_ref": "6" * 48}
    held = ((datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 11), None, None),)
    placeholder_rows, placeholder_intervals, placeholder_actual = analysis_arrangements(
        _arrangements([placeholder], {placeholder["row_ref"]: held})
    )
    assert placeholder_actual == {placeholder["row_ref"]: held} and placeholder_rows[0]["occupied_segments"] == []
    ph_occ_tasks, ph_occ_intervals, ph_actual_refs = expand_resource_tasks(
        placeholder_rows, placeholder_intervals, placeholder_actual
    )
    assert [occupancy_key(t) for t in ph_occ_tasks] == [(placeholder["row_ref"], None)]
    assert ph_occ_tasks[0]["machine"] is None and ph_occ_tasks[0]["operator"] is None
    assert ph_occ_intervals[placeholder["row_ref"], None] == (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 11))
    assert ph_actual_refs == {(placeholder["row_ref"], None)}

    occ_tasks, occ_intervals, actual_refs = expand_resource_tasks(rows, intervals, decoded_actual)
    # 2 multi segments + 1 single real report segment (segment_index=0); the point actual is omitted. Every occupancy
    # row keeps its saved 48-char row_ref and its 0-based segment index (None only for whole reservations/placeholders).
    assert [occupancy_key(t) for t in occ_tasks] == [
        (multi_row["row_ref"], 0), (multi_row["row_ref"], 1), (single_row["row_ref"], 0)]
    assert actual_refs == {occupancy_key(t) for t in occ_tasks}
    assert occ_tasks[1]["machine"] == m2 and occ_tasks[1]["operator"] == o2
    assert occ_intervals[multi_row["row_ref"], 1] == (datetime(2026, 10, 15, 10), datetime(2026, 10, 15, 11))
    assert occ_intervals[single_row["row_ref"], 0] == (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9))

    # Parallel historical actuals on O1 (multi_row seg0 + single_row) produce 0 scheduling conflict.
    o1_rows = [(*occ_intervals[occupancy_key(t)], t) for t in occ_tasks if t["operator"] == o1]
    o1_intervals = ResourceIntervals(o1_rows, actual_row_refs=actual_refs)
    assert o1_intervals.conflict_intervals == [(datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9))]
    assert (
        format_conflict_spans(
            sweep_conflict_spans(
                o1_rows, datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 12), actual_row_refs=actual_refs
            )
        )
        == []
    )

    # A planned row overlapping multi_row seg0 conflicts with it; the conflict names both saved rows.
    planned = {**multi_row, "row_ref": "8" * 48, "operation_ref": "7" * 48, "segment_index": None,
               "start": "2026-10-15T08:30:00", "end": "2026-10-15T09:30:00"}
    mixed = [
        (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9), occ_tasks[0]),
        (datetime(2026, 10, 15, 8, 30), datetime(2026, 10, 15, 9, 30), planned),
    ]
    conflicts = format_conflict_spans(
        sweep_conflict_spans(
            mixed, datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 12), actual_row_refs=actual_refs
        )
    )
    assert len(conflicts) == 1
    assert conflicts[0]["row_refs"] == sorted([multi_row["row_ref"], planned["row_ref"]])

    # Corrupt actual_occupancies shapes are rejected at storage boundary.
    missing_key = {k: v for k, v in saved.items() if k != "actual_occupancies"}
    bad_order = {**saved, "actual_occupancies": {multi_row["row_ref"]: [["2026-10-15T09:00:00", "2026-10-15T09:00:00", 0, 1]]}}
    bad_row = {**saved, "actual_occupancies": {"0" * 48: []}}
    bad_kind = {**saved, "actual_occupancies": {multi_row["row_ref"]: [["2026-10-15T08:00:00", "2026-10-15T09:00:00", 1, 1]]}}
    for bad in (missing_key, bad_order, bad_row, bad_kind):
        with pytest.raises(WorkbenchCommandRejected) as exc:
            analysis_arrangements(bad)
        assert exc.value.code == "candidate_artifact_invalid"

    # Contract B pressure_summary work_available=False.
    unavailable = pressure_summary((), zero_capacity_resources=0, work_available=False)
    assert unavailable["state"] == "unavailable"
    assert unavailable["count"] is None and unavailable["resource_count"] is None


def test_precomputed_changeover_summary_skips_event_expansion_until_events_requested(candidate_case):
    """default_changeovers['events'] 不含成员字段，metrics/public_summary/events 全程不经 Memberships.expand。"""
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from tests.workbench.run_candidate_support import compute

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.operation(seq=2, op_type_id="T2", op_type_name="Drilling")
    case.conn.commit()
    run_ref, refs = compute(case)
    cand_ref = refs[0]

    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(selected_candidate_ref=cand_ref, reference_candidate_ref=cand_ref),
        )
        raw_events = source._candidate_models[cand_ref]["summary"]["default_changeovers"]["events"]
        assert len(raw_events) == 1

        expanded_objects = []
        orig_expand = source.memberships.expand

        def track_expand(value, **kwargs):
            expanded_objects.append(value)
            return orig_expand(value, **kwargs)

        source.memberships.expand = track_expand
        metrics = source.changeovers.metrics(cand_ref)
        summary = source.changeovers.public_summary()
        assert metrics["type_changeover_count"]["value"] == 1
        assert metrics["changed_machine_count"]["value"] == 1
        assert summary["after"]["type_changeover_count"]["value"] == 1
        assert all(obj is not raw_events for obj in expanded_objects)

        events = source.changeovers.events(cand_ref)
        assert events is raw_events
        assert len(events) == 1
        assert events[0]["previous_type_ref"] != events[0]["next_type_ref"]
        assert all(obj is not raw_events for obj in expanded_objects)
        assert source.changeovers.events(cand_ref) is raw_events
        assert all(obj is not raw_events for obj in expanded_objects)
