"""Saved projections retain exact permanent memberships and archive failures."""

from datetime import datetime
from typing import Any

from core.services.workbench.facts.decision_read_models import Memberships, analysis_arrangements
from core.shared.strict_json import canonical_json
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_decision_support import FIRST_READ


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
        "retention_reason": "none", "data_gaps": [], "machine": None, "operator": None,
        "supplier": {"ref": supplier_ref, "label": "来源一名称"},
        "occupied_machine_refs": [], "occupied_operator_refs": [], "occupied_segments": []}
    second = {**base, "row_ref": "e" * 48, "operation_ref": "3" * 48, "supplier": {"ref": supplier_ref, "label": "来源二名称"}}
    # 零工时工序选好了设备和人员，只是不占时间。
    point = {**base, "row_ref": "f" * 48, "operation_ref": "4" * 48, "source": "internal",
        "machine": {"ref": machine_ref, "label": "车床"}, "operator": {"ref": operator_ref, "label": "操作工"}, "supplier": None,
        "end": base["start"], "event_kind": "point", "occupies_resources": False}
    original = [base, second, point]
    saved = _arrangements(original, {})
    rows, intervals = analysis_arrangements(saved)
    expected = [
        {**base, "duration_seconds": 3600.0},
        {**second, "duration_seconds": 3600.0},
        {**point, "duration_seconds": 0.0},
    ]
    assert rows == expected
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
    source._candidate_models, source._analysis = {candidate_ref: {}}, {}
    source.memberships = TrackedMemberships({"operation_refs": op_refs, "batch_refs": [base["batch_ref"]],
                                            "operation_sets": [[0, 1, 2]], "batch_sets": [[0]]})

    def read_model(key, fields):
        loaded_fields.append((key, fields))
        return {"run_ref": run_ref, "arrangements_json": canonical_json(saved)}

    source.repo = SimpleNamespace(candidate_read_model=read_model)
    tasks = source.analysis_tasks("reference")
    assert tasks == expected and source.analysis_tasks(candidate_ref) is tasks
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
        "value": 1, "state": "complete",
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

    makespan = {"value": 4.0, "total_count": 1, "state": "complete"}
    scope_changed = metric_delta(defs["makespan_hours"], makespan, makespan, makespan_comparable=False)
    assert scope_changed["state"] == "different_coverage"
    assert scope_changed["reason"] == {"code": "work_scope_changed", "message": "比较的工序范围不同"}


def test_resource_ratio_deltas_tell_confirmed_idle_from_missing_ratios():
    from core.services.workbench.facts.decision_read_models import resource_ratio_deltas

    def side(state, available, ratio, *, occupied=None):
        hours_used = occupied if occupied is not None else (None if ratio is None else available * ratio)
        return {"state": state, "available_hours": available, "occupied_hours": hours_used, "summed_load_hours": hours_used,
                "utilization_ratio": ratio, "demand_ratio": ratio, "peak_utilization": ratio}

    # 已确认休息的资源窗口与没有资源的种类汇总，两侧都没有可排容量：比例不适用。
    for idle in (side("complete", 0, None), side("not_applicable", 0, None)):
        assert {value["state"] for value in resource_ratio_deltas(idle, idle).values()} == {"not_applicable"}
    # 参照侧缺安排时即使班表确认为 0 也只是缺值。
    assert resource_ratio_deltas(side("partial", 0, None), side("complete", 0, None))["utilization_ratio"] == {
        "value": None, "state": "unavailable", "direction": "neutral", "reference_value": None, "selected_value": None,
        "reason": None}
    same = resource_ratio_deltas(side("complete", 8, 0.5), side("complete", 8, 0.5))["peak_utilization"]
    assert (same["state"], same["value"], same["direction"]) == ("comparable", 0, "equal")
    # 同班表容量下的等比（2.4/6 与 2.4/6 同为 40%）与精确步长（6.1/8 - 5.7/8 = 0.05、4.8/6 - 2.4/6 = 0.4）保持精确无浮点尾差。
    equal_same = resource_ratio_deltas(side("complete", 6.0, 0.4, occupied=2.4), side("complete", 6.0, 0.4, occupied=2.4))
    for field in ("utilization_ratio", "demand_ratio", "peak_utilization"):
        assert (equal_same[field]["state"], equal_same[field]["value"], equal_same[field]["direction"]) == (
            "comparable", 0.0, "equal")
    exact_step = resource_ratio_deltas(side("complete", 8.0, 5.7 / 8, occupied=5.7), side("complete", 8.0, 6.1 / 8, occupied=6.1))
    assert exact_step["utilization_ratio"]["value"] == 0.05 and repr(exact_step["utilization_ratio"]["value"]) == "0.05"
    exact_6h = resource_ratio_deltas(side("complete", 6.0, 2.4 / 6, occupied=2.4), side("complete", 6.0, 4.8 / 6, occupied=4.8))
    assert exact_6h["utilization_ratio"]["value"] == 0.4 and repr(exact_6h["utilization_ratio"]["value"]) == "0.4"


def test_decision_completion_reuses_common_and_delivery_comparable_caches():
    from core.services.workbench.facts.delivery_projection import delivery_summary, known_delivery_batch_refs
    from core.services.workbench.run.decision_completion import DecisionCompletion

    b1_planned = {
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
    b1_actual = {**b1_planned, "delivery_source": "completed_actual"}
    b2_delayed = {
        **b1_planned,
        "batch_ref": "b2",
        "risk": "overdue",
        "is_overdue": True,
        "delay_hours": 2.5,
    }

    class FakeSource:
        baseline = {"state": "available"}

        def __init__(self, *, batch_refs, complete_by_side, rows_by_side, all_comparable, comparable_by_ref):
            self.batch_refs = list(batch_refs)
            self._complete_by_side = complete_by_side
            self._rows_by_side = rows_by_side
            self._all_comparable = all_comparable
            self._comparable_by_ref = comparable_by_ref
            self.calls = []

        @staticmethod
        def computation_key(key):
            return key

        def saved_projection(self, key, field):
            assert field == "completion"
            self.calls.append(("saved_projection", key, field))
            return {"complete_batch_refs": list(self._complete_by_side[key])}

        def side_delivery_summary(self, key):
            self.calls.append(("side_delivery_summary", key))
            return delivery_summary(list(self._rows_by_side[key].values()))

        def delivery_covered_batch_refs(self, key):
            self.calls.append(("delivery_covered_batch_refs", key))
            return known_delivery_batch_refs(list(self._rows_by_side[key].values()))

        def side_delivery_rows(self, key, batch_refs):
            self.calls.append(("side_delivery_rows", key, tuple(batch_refs)))
            side_rows = self._rows_by_side[key]
            return {ref: side_rows[ref] for ref in batch_refs}

        def pair_impact_aggregate(self, key):
            self.calls.append(("pair_impact_aggregate", key))
            return {"all_comparable": self._all_comparable[key]}

        def pair_comparable_by_refs(self, key, batch_refs):
            self.calls.append(("pair_comparable_by_refs", key, tuple(batch_refs)))
            pair_map = self._comparable_by_ref[key]
            return {ref: pair_map[ref] for ref in batch_refs}

        def delivery(self, key):
            raise AssertionError(f"common() 不应触发全量 delivery({key!r})")

    # 1) 全量共同排齐走 side_delivery_summary + pair_impact_aggregate 快路径并缓存复用。
    full_source = FakeSource(
        batch_refs=["b1"],
        complete_by_side={"reference": ["b1"], "cand-1": ["b1"]},
        rows_by_side={"reference": {"b1": b1_planned}, "cand-1": {"b1": b1_actual}},
        all_comparable={"cand-1": False, "reference": True},
        comparable_by_ref={},
    )
    full_completion = DecisionCompletion(full_source)
    first = full_completion.common("cand-1")
    second = full_completion.common("cand-1")
    assert first is second
    assert first["common_completed_batch_refs"] == ["b1"]
    assert first["metric_deltas"]["total_tardiness_hours"]["reason"]["code"] == "delivery_basis_changed"
    assert first["common_delivery"]["reason"]["code"] == "delivery_basis_changed"
    assert full_source.calls == [
        ("saved_projection", "reference", "completion"),
        ("saved_projection", "cand-1", "completion"),
        ("side_delivery_summary", "reference"),
        ("side_delivery_summary", "cand-1"),
        ("pair_impact_aggregate", "cand-1"),
        ("delivery_covered_batch_refs", "reference"),
        ("delivery_covered_batch_refs", "cand-1"),
    ]
    assert full_completion.delivery_comparable("cand-1") is False
    assert full_completion.delivery_comparable("reference") is True

    # 2) 部分共同排齐（如 25->26 插单含未排齐/新批次）走 side_delivery_rows + pair_comparable_by_refs 窄路径并缓存复用。
    b2_incomplete_ref = {
        **b2_delayed,
        "schedule_complete": False,
        "completion_state": "incomplete",
        "planned_finish": None,
        "risk": "unknown",
        "is_overdue": None,
        "delay_hours": None,
    }
    partial_source = FakeSource(
        batch_refs=["b1", "b2"],
        complete_by_side={"reference": ["b1"], "cand-2": ["b1", "b2"]},
        rows_by_side={
            "reference": {"b1": b1_planned, "b2": b2_incomplete_ref},
            "cand-2": {"b1": {**b1_planned, "is_overdue": True, "risk": "overdue", "delay_hours": 1.5}, "b2": b2_delayed},
        },
        all_comparable={"cand-2": True, "reference": True},
        comparable_by_ref={"cand-2": {"b1": True, "b2": True}},
    )
    partial_completion = DecisionCompletion(partial_source)
    narrow_first = partial_completion.common("cand-2")
    narrow_second = partial_completion.common("cand-2")
    assert narrow_first is narrow_second
    assert narrow_first["common_completed_batch_refs"] == ["b1"]
    assert narrow_first["common_delivery"]["delay_delta_hours"] == 1.5
    assert narrow_first["common_delivery"]["overdue_delta_count"] == 1
    assert partial_source.calls == [
        ("saved_projection", "reference", "completion"),
        ("saved_projection", "cand-2", "completion"),
        ("side_delivery_rows", "reference", ("b1",)),
        ("side_delivery_rows", "cand-2", ("b1",)),
        ("pair_comparable_by_refs", "cand-2", ("b1",)),
    ]
    assert partial_completion.delivery_comparable("cand-2") is True
    assert partial_completion.delivery_comparable("reference") is True


def test_actual_occupancies_roundtrip_expand_and_reject_corrupt(monkeypatch):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.facts import decision_read_models
    from core.services.workbench.facts.decision_read_model import _arrangements
    from core.services.workbench.facts.decision_read_models import build_segments_by_row, expand_resource_tasks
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
        "retention_reason": "report_protected", "data_gaps": [], "machine": m1, "operator": o1, "supplier": None,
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
    wip_row = {
        **multi_row, "row_ref": "7" * 48, "operation_ref": "8" * 48,
        "start": "2026-10-15T13:00:00", "end": "2026-10-15T15:00:00",
        "retention_reason": "wip_continuation", "machine": m2, "operator": o2,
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
        wip_row["row_ref"]: (
            (datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 11), m1, o1),
        ),
    }
    saved = _arrangements([multi_row, single_row, point_row, wip_row], actual_map)
    rows, intervals = analysis_arrangements(saved)
    segments_by_row = build_segments_by_row(rows, intervals, actual_map)
    assert [
        [(seg.role, seg.start, seg.end, seg.machine, seg.operator) for seg in segments_by_row[row["row_ref"]]]
        for row in rows
    ] == [
        [("actual", datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9), m1, o1),
         ("actual", datetime(2026, 10, 15, 10), datetime(2026, 10, 15, 11), m2, o2)],
        [("actual", datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 9), m2, o1)],
        [],
        [("actual", datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 11), m1, o1),
         ("planned", datetime(2026, 10, 15, 13), datetime(2026, 10, 15, 15), m2, o2)],
    ]
    # Each restored row expands via arrangement_segments: explicit actual/planned roles + occupied_*_refs.
    assert [row["occupied_segments"] for row in rows] == [
        [{"role": "actual", "start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "machine": m1, "operator": o1},
         {"role": "actual", "start": "2026-10-15T10:00:00", "end": "2026-10-15T11:00:00", "machine": m2, "operator": o2}],
        [{"role": "actual", "start": "2026-10-15T08:00:00", "end": "2026-10-15T09:00:00", "machine": m2, "operator": o1}],
        [],
        [{"role": "actual", "start": "2026-10-15T08:00:00", "end": "2026-10-15T11:00:00", "machine": m1, "operator": o1},
         {"role": "planned", "start": "2026-10-15T13:00:00", "end": "2026-10-15T15:00:00", "machine": m2, "operator": o2}],
    ]
    assert [row["occupied_machine_refs"] for row in rows] == [
        [m1["ref"], m2["ref"]], [m2["ref"]], [], [m1["ref"], m2["ref"]],
    ]
    assert [row["occupied_operator_refs"] for row in rows] == [
        [o1["ref"], o2["ref"]], [o1["ref"]], [], [o1["ref"], o2["ref"]],
    ]
    # expand_resource_tasks 直接消费 segments_by_row，不再重调 arrangement_segments。
    with monkeypatch.context() as no_reexpand:
        no_reexpand.setattr(
            decision_read_models,
            "arrangement_segments",
            lambda **kwargs: (_ for _ in ()).throw(AssertionError("expand_resource_tasks must not re-expand segments")),
        )
        occ_tasks, occ_intervals, actual_refs = expand_resource_tasks(rows[:3], segments_by_row)
    # 2 multi segments + 1 single real report segment (segment_index=0); the point actual is omitted. Every occupancy
    # row keeps its saved 48-char row_ref and its 0-based segment index (None only for whole planned reservations).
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


def test_changeover_reads_slice_the_saved_occupancy_without_the_run_archive_in_every_window(candidate_case):
    """默认窗口与自选窗口的换型统计、摘要与事件都切候选保存的同一份紧凑占用：不载入运行归档，也不解码候选安排。"""
    from datetime import timedelta

    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.operation(seq=2, op_type_id="T2", op_type_name="Drilling")
    case.conn.commit()
    run_ref, refs = compute(case)
    cand_ref = refs[0]
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        with CandidateStore(case.conn).snapshot():
            store, window = CandidateStore(case.conn), {}
            for _ in range(2):
                source = DecisionSource(store, run_ref, admitted_query=admit_decision_query(
                    selected_candidate_ref=cand_ref, reference_candidate_ref=cand_ref, **window))
                metrics = source.changeovers.metrics(cand_ref)
                summary = source.changeovers.public_summary()
                event, = source.changeovers.events(cand_ref)
                assert metrics["type_changeover_count"]["value"] == metrics["changed_machine_count"]["value"] == 1
                assert summary["after"]["type_changeover_count"]["value"] == 1
                assert event["previous_type_ref"] != event["next_type_ref"]
                assert source._saved_run is None
                # 第二轮换成只框住这次切换后序开工前后一小时的窗口。
                next_start = datetime.fromisoformat(event["next_start"])
                window = {"range_start": (next_start - timedelta(hours=1)).isoformat(),
                          "range_end": (next_start + timedelta(hours=1)).isoformat()}
    finally:
        case.conn.set_trace_callback(None)
    assert not any("arrangements_json" in sql for sql in statements)


def test_b5r2_a6_a7_wip_continuation_machine_change_parity_and_full_envelope_drill(candidate_case):
    """A6 + A7：前一日/上午 M1 报工、次日/下午转 M2 续占时，/analysis、/comparison 与明细改机数同为 1 道，
    且工序/批次/换型/推荐钻取包络均涵盖前一日历史实绩段。"""
    from contextlib import nullcontext

    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.candidate_analysis import read_candidate_analysis
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.decision import decision_overview
    from core.services.workbench.run.decision_queries import admit_detail_filters, decision_details, normalize_filters
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.test_version_frozen_segments_and_reads import _op_ref, _register_pause, _report

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','二号机床')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','二号操作工')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level) VALUES ('O2','T1','normal')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level) VALUES ('O2','T2','normal')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=2.0, machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    # B2 工序（T2）排在 M2 上，随后与 B1.op1 在 M2 续占段（T1）构成换型事件，验证换型与推荐钻取覆盖前一日实绩。
    case.batch("B2", quantity=1, due_date="2026-09-12")
    case.operation("B2", seq=1, op_type_id="T2", op_type_name="Drilling", unit_hours=1.0, machine_id="M2", operator_id="O2")
    case.conn.commit()

    # 1. 先采纳 v1（2026-09-09 起，B1.op1 排在 M1/O1）。
    _, v1_refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"))
    v1_out = adoption_service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "b5r2-a6-a7-adopt-v1", INTENT)
    assert v1_out["result"] == "committed", v1_out
    v1_version = v1_out["data"]["official_plan"]["version"]
    op1_ref = _op_ref(case.conn, case.op_id)
    m1_ref, m2_ref = case.ref("machine", "M1"), case.ref("machine", "M2")
    o1_ref = case.ref("operator", "O1")

    # 2. 前一日（2026-09-09 14:00-16:00）在 M1/O1 报工 1 件并暂停，随后改由 M2/O2 从次日（2026-09-10）续占余段。
    _report(case, v1_version, case.op_id, "2026-09-09T14:00:00", m1_ref, o1_ref,
            end="2026-09-09T16:00:00", qty=1, hours=2.0)
    _register_pause(case.conn, op1_ref, now=datetime(2026, 9, 9, 16, 30), key="b5r2-a6-a7-pause-001", reason="换机转M2")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id=?", (case.op_id,))
    case.conn.commit()

    accepted = case.accept(key="b5r2-a6-a7-run-v2-01", settings=case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-12"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    run_ref = run["run_ref"]
    cand_ref = run["candidates"][0]["candidate_ref"]
    b1_ref = case.ref("batch", "B1")

    # 3. A6：/analysis、/comparison 汇总与决策明细改机数同为 1 道（M1 -> M1+M2）。
    analysis, _ = read_candidate_analysis(case.conn, cand_ref, **FIRST_READ)
    comparison, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref), **FIRST_READ)
    assert analysis["metrics"]["machine_change_count"]["value"] == 1
    assert comparison["machine_changes"]["count"] == 1
    assert comparison["machine_changes"]["operation_refs"] == [op1_ref]

    with CandidateStore(case.conn).snapshot():
        source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=cand_ref,
            ),
        )
        # 紧凑读模型重开后的 occupied_segments 含前日 M1 实绩与次日 M2 计划尾段。
        op1_arr = source.operation_arrangements(cand_ref)[op1_ref]
        assert [s["role"] for s in op1_arr["occupied_segments"]] == ["actual", "planned"]
        assert op1_arr["occupied_machine_refs"] == [m1_ref, m2_ref]

        # 4. A7：工序/批次钻取包络均向左拓宽覆盖前一日 2026-09-09T14:00:00，但行比较列 start_us 仍保持次日预约起点。
        op_details = decision_details(
            source, admit_detail_filters(source, "operations", normalize_filters("operations", batch_ref=b1_ref))
        )
        op_item = next(row for row in op_details["items"] if row["operation_ref"] == op1_ref)
        assert op_item["machine_changed"] is True
        assert op_item["after"]["start"].startswith("2026-09-10")
        assert op_item["drill"]["selected"]["range_start"] == "2026-09-09T14:00:00"
        assert op_item["drill"]["selected"]["drill_range_adjusted"] is True

        batch_details = decision_details(
            source, admit_detail_filters(source, "batches", normalize_filters("batches", batch_ref=b1_ref))
        )
        batch_item = next(row for row in batch_details["items"] if row["batch_ref"] == b1_ref)
        assert batch_item["machine_change_count"] == 1
        assert batch_item["drill"]["selected"]["range_start"] == "2026-09-09T14:00:00"
        assert batch_item["drill"]["selected"]["drill_range_adjusted"] is True

        # 换型明细与推荐换型证据钻取同样覆盖前一日 2026-09-09T14:00:00。
        co_events, _ = source.changeovers.paged_impacts(
            {"event_side": "selected", "machine_ref": m2_ref, "sort": "next_start", "order": "asc"},
            offset=0,
            size=10,
        )
        assert len(co_events) == 1
        target_side = "next" if co_events[0]["next"]["operation_ref"] == op1_ref else "previous"
        assert co_events[0]["drill"][target_side]["range_start"] == "2026-09-09T14:00:00"
        if target_side == "next":
            ov = decision_overview(source)
            co_diff = next(
                item
                for item in ov["recommendation"]["current_comparison"]["all_differences"]
                if item["metric_key"] == "type_changeover_count"
            )
            assert co_diff["supporting_refs"][0]["drill"]["range_start"] == "2026-09-09T14:00:00"


def test_arrangement_resource_refs_collects_primary_and_occupied_segments():
    from core.services.workbench.facts.arrangement_segments import arrangement_resource_refs

    arrangement = {
        "machine": {"ref": "m1", "label": "M1"},
        "operator": {"ref": "o1", "label": "O1"},
        "occupied_segments": [
            {"role": "actual", "machine": {"ref": "m0", "label": "M0"}, "operator": None},
            {"role": "planned", "machine": {"ref": "m2", "label": "M2"}, "operator": {"ref": "o2", "label": "O2"}},
        ],
    }
    assert list(arrangement_resource_refs(arrangement)) == ["m1", "o1", "m0", "m2", "o2"]
    assert list(arrangement_resource_refs({"machine": None, "operator": None, "occupied_segments": []})) == []
