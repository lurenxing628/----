"""Actual type identity, full-sequence predecessors and incomplete event facts."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

from core.algorithm_contracts.changeover_events import CHANGEOVER_METRIC_VERSION, count_known_changeovers
from core.algorithm_runtime.resource_quality import MachineTypeState, slot_changeover_penalty
from core.algorithm_runtime.run_state import ScheduleRunState
from core.algorithm_runtime.runtime_state import update_machine_last_state
from core.algorithms.greedy.internal_operation import _build_internal_result
from core.services.capacity.plan_calendar_intervals import instant
from core.services.scheduler.run.freeze_window_seed_rows import build_seed_results
from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_result_item
from core.services.workbench.facts.changeovers import changeover_projection
from core.services.workbench.facts.decision_metrics import metric_definitions, metric_delta
from core.services.workbench.facts.decision_read_model import _precompute_changeover_side
from core.services.workbench.facts.decision_read_models import build_changeover_metrics, expand_resource_tasks
from core.services.workbench.run.decision_changeovers import DecisionChangeovers
from core.services.workbench.run.decision_source import DecisionSource
from tests._support.algo_operations import make_algo_op

DAY = "2026-09-09"
MACHINE = {"ref": "machine:one", "label": "归档设备"}


def at(hour):
    return DAY + "T" + hour


# Every row of these cases starts on DAY: its whole day covers each row's machine time.
WHOLE_DAY = {"start": instant(at("00:00:00")), "end": instant("2026-09-10T00:00:00")}


def task(ref, type_ref, label, start, end, **values):
    return {"row_ref": "row:" + ref, "operation_ref": "operation:" + ref, "source": "internal", "machine": MACHINE,
            "process_type_ref": type_ref, "process_type_label": label, "start": start, "end": end, **values}


def intervals_of(rows):
    return {row["row_ref"]: (instant(row["start"]), instant(row["end"])) for row in rows}


def occupancy_of(rows, actual=None):
    """The rows' resource occupancy rows and intervals, as every changeover reader builds them."""
    occupancy, intervals, _ = expand_resource_tasks(rows, intervals_of(rows), actual or {})
    return occupancy, intervals


def changeovers(rows, actual=None, **values):
    """The rows' changeovers with saved arrangements; every row's operation is in scope unless a case names its own
    ``next_operation_refs``, as each production reader passes its scope."""
    occupancy, intervals = occupancy_of(rows, actual)
    scope = {"next_operation_refs": [row["operation_ref"] for row in rows], **values}
    return changeover_projection(occupancy, task_intervals=intervals, work_available=True, **scope)


def decision_summary(reference, candidate, subjects):
    """The decision's changeover summary of two sides under the fixed window 08:00-10:00 (``DecisionChangeovers``)."""
    sides = {"reference": reference, "candidate": candidate}
    source = SimpleNamespace(computation_key=lambda key: key, precomputed_changeovers=lambda _key: None,
        baseline={"state": "available"}, operation_refs=subjects, selected_ref="candidate",
        scope={"range_start": at("08:00:00"), "range_end": at("10:00:00")},
        window_bounds=(datetime.fromisoformat(at("08:00:00")), datetime.fromisoformat(at("10:00:00"))),
        occupancy=lambda key: expand_resource_tasks(sides[key], intervals_of(sides[key]), {}))
    source.arrangement_available = lambda key: DecisionSource.arrangement_available(source, key)
    return DecisionChangeovers(source).public_summary()


def test_actual_type_identity_drives_shared_events_and_runtime_result_seed_count():
    rows = [task("a", "type:T1", "车削", at("08:00:00"), at("09:00:00")),
            task("b", "type:T1", "精车", at("09:00:00"), at("10:00:00")),
            task("c", "type:T2", "精车", at("10:00:00"), at("11:00:00")),
            task("point", "type:T3", "磨削", at("09:30:00"), at("09:30:00"), event_kind="point", occupies_resources=False),
            task("external", "type:T3", "磨削", at("09:00:00"), at("10:00:00"), source="external")]
    projected = changeovers(rows, **WHOLE_DAY)
    # Point events and external work hold no machine time: the window's members are the three machine rows.
    assert projected["covered_operation_refs"] == [row["operation_ref"] for row in rows[:3]]
    assert projected["state"] == "complete" and projected["count"] == projected["known_count"] == 1
    assert projected["changed_machine_count"] == projected["known_changed_machine_count"] == 1
    event = projected["events"][0]
    assert (event["previous_operation_ref"], event["next_operation_ref"]) == ("operation:b", "operation:c")
    assert event["previous_type"] == event["next_type"] == "精车"
    assert event["previous_type_ref"] == "type:T1" and event["next_type_ref"] == "type:T2"
    # Fresh internal results and frozen seed coercion carry real IDs into the
    # same event rule, including same ID/different name and different ID/same name.
    operations = [make_algo_op(id=index + 1, op_code=str(index), seq=index + 1, op_type_id=type_ref, op_type_name=label)
                  for index, (type_ref, label) in enumerate((("T1", "车削"), ("T1", "精车"), ("T2", "精车")))]
    first = _build_internal_result(op=operations[0], batch_id="B1", machine_id="M1", operator_id="O1",
                                  estimate=SimpleNamespace(start_time=datetime.fromisoformat(rows[0]["start"]),
                                                           end_time=datetime.fromisoformat(rows[0]["end"])))
    seeds = build_seed_results({2, 3}, op_by_id={op.id: op for op in operations}, seed_tmp={
        index + 1: {"row": {"machine_id": "M1", "operator_id": "O1"},
                    "start_time": datetime.fromisoformat(rows[index]["start"]), "end_time": datetime.fromisoformat(rows[index]["end"])}
        for index in (1, 2)})
    results = [first] + [coerce_seed_result_item(row) for row in seeds]
    assert count_known_changeovers({"M1": list(reversed(results))}, candidate_op_ids={r.op_id for r in results}) == projected["count"]
    state, ends = MachineTypeState(), {}
    update_machine_last_state(last_end_by_machine=ends, last_op_type_by_machine=state, machine_id="M1",
                              start_time=first.start_time, end_time=first.end_time, op_id=first.op_id,
                              op_type_id=first.op_type_id, seed_mode=False)
    same = slot_changeover_penalty(state, op=operations[1], machine_id="M1", start=results[1].start_time,
                                    end=results[1].end_time)
    different = slot_changeover_penalty(state, op=make_algo_op(id=3, op_type_id="T2", op_type_name="车削"),
                                         machine_id="M1", start=results[1].start_time, end=results[1].end_time)
    assert same == 0 and different == 1
    # A point event, fresh or seeded, is an event only: no busy hours, tail end, tail type or neighbour row.
    point = datetime.fromisoformat(at("09:30:00"))
    point_result = replace(first, op_id=4, op_code="point", start_time=point, end_time=point,
                           op_type_name="磨削", op_type_id="T3")
    run = ScheduleRunState(base_time=first.start_time)
    run.record_dispatch_success(first)
    run.record_dispatch_success(point_result)
    run.record_seed_result(replace(point_result, op_id=5), occupancies=())
    assert run.last_end_by_machine == {"M1": first.end_time}
    assert dict(run.last_op_type_by_machine) == {"M1": first.op_type_id}
    assert run.machine_busy_hours == {"M1": 1.0} and run.operator_busy_hours == {"O1": 1.0}
    assert slot_changeover_penalty(run.last_op_type_by_machine, op=operations[1], machine_id="M1", start=point,
                                   end=results[2].end_time) == 0
    assert slot_changeover_penalty(run.last_op_type_by_machine, op=operations[2], machine_id="M1", start=point, end=point) == 0
    point_only = ScheduleRunState(base_time=point)
    point_only.record_dispatch_success(point_result)
    assert point_only.last_end_by_machine == {} and dict(point_only.last_op_type_by_machine) == {}
    assert slot_changeover_penalty(point_only.last_op_type_by_machine, op=operations[1], machine_id="M1", start=point,
                                   end=results[2].end_time) == 0
    assert slot_changeover_penalty(None, op=operations[1], machine_id="M1", start=point, end=results[2].end_time) == 0


def test_window_uses_next_start_and_retains_full_sequence_predecessor():
    rows = [task("before", "T1", "车削", at("07:00:00"), at("08:00:00")),
            task("inside", "T2", "铣削", at("08:00:00"), at("09:00:00")),
            task("right", "T1", "车削", at("10:00:00"), at("11:00:00"))]
    result = changeovers(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")),
                         next_operation_refs=["operation:inside", "operation:right"])
    assert result["count"] == 1 and len(result["events"]) == 1
    # The predecessor outside the window is sequence evidence only, and the later operation no member.
    assert result["covered_operation_refs"] == ["operation:inside"]
    event = result["events"][0]
    assert event["next_start"] == at("08:00:00") and event["previous_start"] == at("07:00:00")
    assert event["previous_row_ref"] == "row:before" and event["next_row_ref"] == "row:inside"
    assert changeovers(rows, start=instant(at("09:00:00")), end=instant(at("10:00:00")))["count"] == 0
    difference = decision_summary(rows, rows[2:], {"operation:inside", "operation:right"})["deltas"]["type_changeover_count"]
    assert difference["state"] == "different_coverage" and difference["value"] is None


def test_moving_one_operation_out_of_the_window_changes_its_members_not_the_whole_batch():
    first = [task("w", "T1", "车削", at("08:00:00"), at("08:30:00")),
             task("x", "T2", "铣削", at("08:30:00"), at("09:00:00")),
             task("y", "T1", "车削", at("09:00:00"), at("09:30:00")),
             task("z", "T2", "铣削", at("09:30:00"), at("10:00:00"))]
    # Candidate B keeps the same batch of four operations but starts y at 10:30, after the window.
    second = [dict(row, start=at("10:30:00"), end=at("11:00:00")) if row["row_ref"] == "row:y" else row for row in first]
    subjects = {row["operation_ref"] for row in first}
    before, after = (changeovers(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")),
                                 next_operation_refs=subjects)
                     for rows in (first, second))
    assert (before["count"], after["count"]) == (3, 1)
    assert before["covered_operation_refs"] == ["operation:w", "operation:x", "operation:y", "operation:z"]
    assert after["covered_operation_refs"] == ["operation:w", "operation:x", "operation:z"]
    previous, selected = (build_changeover_metrics(projected)["type_changeover_count"] for projected in (before, after))
    assert (previous["total_count"], selected["total_count"]) == (4, 3)
    definition = next(row for row in metric_definitions() if row["key"] == "type_changeover_count")
    for difference in (metric_delta(definition, selected, previous),
                       decision_summary(first, second, subjects)["deltas"]["type_changeover_count"]):
        assert (difference["state"], difference["direction"], difference["value"]) == ("different_coverage", "neutral", None)


def test_unplaced_row_blocking_an_empty_window_leaves_unknown_work():
    # Another batch's earlier row without a machine may sit before any next start; no work in scope starts inside.
    rows = [task("unplaced", "T1", "车削", at("06:00:00"), at("07:00:00"), machine=None),
            task("later", "T2", "铣削", at("12:00:00"), at("13:00:00"))]
    projected = changeovers(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")),
                            next_operation_refs=["operation:later"])
    assert projected["state"] == "partial" and projected["count"] is None and projected["covered_operation_refs"] == []
    assert projected["unknown_count"] == 1
    assert [(item["code"], item["row_ref"]) for item in projected["issues"]] == [("resource_identity_unknown", "row:unplaced")]
    metric = build_changeover_metrics(projected)["type_changeover_count"]
    assert (metric["value"], metric["total_count"], metric["unknown_count"], metric["known_count"]) == (None, 1, 1, 0)


def test_duplicate_operation_segments_keep_raw_rows_without_self_conflicts():
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("a", "T1", "车削", at("08:00:00"), at("11:00:00")),
            task("b", "T2", "铣削", at("11:00:00"), at("12:00:00"))]
    actual = {
        "row:a": (
            (instant(at("08:00:00")), instant(at("10:00:00")), MACHINE, operator),
            (instant(at("09:00:00")), instant(at("11:00:00")), MACHINE, operator),
        )
    }
    normal = changeovers(rows, actual, **WHOLE_DAY)
    assert normal["count"] == 1 and normal["conflict"] is False
    assert normal["events"][0]["previous_row_ref"] == "row:a"
    assert normal["events"][0]["previous_segment_index"] == 1
    rows[-1]["start"] = at("10:30:00")
    conflicting = changeovers(rows, actual, **WHOLE_DAY)
    assert conflicting["state"] == "partial" and conflicting["count"] is None
    assert conflicting["known_count"] == 1 and conflicting["conflict"] is True and conflicting["conflict_count"] == 1
    assert conflicting["events"][0]["overlap"] is True and conflicting["events"][0]["state"] == "partial"


def test_outside_window_conflicting_predecessor_does_not_steal_known_window_member():
    machine_two = {"ref": "machine:two", "label": "二号设备"}
    rows = [
        task("pre", "T1", "车削", at("07:00:00"), at("08:30:00")),
        task("in_m1", "T2", "铣削", at("08:00:00"), at("09:00:00")),
        task("in_m2", "T1", "车削", at("08:00:00"), at("09:00:00"), machine=machine_two),
    ]
    refs = {row["operation_ref"] for row in rows}
    projected = changeovers(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")), next_operation_refs=refs)
    assert projected["state"] == "partial" and projected["count"] is None
    assert projected["covered_operation_refs"] == ["operation:in_m1", "operation:in_m2"]
    assert projected["unknown_count"] == 1
    metric = build_changeover_metrics(projected)["type_changeover_count"]
    assert (metric["total_count"], metric["unknown_count"], metric["known_count"]) == (2, 1, 1)


def test_missing_type_is_a_barrier_and_missing_work_is_unavailable():
    rows = [task("a", "T1", "车削", at("08:00:00"), at("09:00:00")),
            task("missing", None, "精车", at("09:00:00"), at("10:00:00")),
            task("c", "T2", "铣削", at("10:00:00"), at("11:00:00"))]
    result = changeovers(rows, **WHOLE_DAY)
    assert result["count"] is None and result["known_count"] == 0 and result["events"] == []
    # The missing type leaves both its own changeover and the next operation's unknown.
    assert result["unknown_count"] == 2 and result["issues"][0]["code"] == "process_type_unknown"
    missing_source = changeover_projection([], work_available=False, next_operation_refs=[], task_intervals={}, **WHOLE_DAY)
    assert missing_source["count"] is missing_source["known_count"] is None and missing_source["state"] == "unavailable"
    assert missing_source["unknown_count"] == 1 and missing_source["covered_operation_refs"] == []
    known_empty = changeover_projection([], work_available=True, next_operation_refs=[], task_intervals={}, **WHOLE_DAY)
    assert known_empty["count"] == known_empty["known_count"] == 0 and known_empty["state"] == "complete"


def test_unknown_work_counts_permanent_operations_not_conflicting_segments():
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("n", "T1", "车削", at("06:00:00"), at("07:00:00")),
            task("a", "T2", "铣削", at("08:00:00"), at("12:00:00")),
            task("b", "T3", "磨削", at("08:30:00"), at("12:30:00"))]
    # Each of a and b ran in three reported segments that overlap the other's on the same machine.
    actual = {"row:" + ref: tuple((instant(at(low)), instant(at(high)), MACHINE, operator) for low, high in spans)
              for ref, spans in (("a", (("08:00:00", "09:00:00"), ("09:30:00", "10:30:00"), ("11:00:00", "12:00:00"))),
                                 ("b", (("08:30:00", "09:15:00"), ("10:00:00", "10:45:00"), ("11:30:00", "12:30:00"))))}
    refs = {row["operation_ref"] for row in rows}
    projected = changeovers(rows, actual, next_operation_refs=refs, **WHOLE_DAY)
    assert projected["state"] == "partial" and projected["conflict_count"] == 3 and projected["unknown_count"] == 2
    metric = build_changeover_metrics(projected)["type_changeover_count"]
    assert (metric["total_count"], metric["unknown_count"], metric["known_count"]) == (3, 2, 1)
    assert metric["covered_operation_refs"] == sorted(refs)


def test_affected_predecessor_outside_scope_leaves_selected_successor_unknown():
    rows = [task("r", "T1", "车削", at("07:00:00"), at("08:00:00")),
            task("p", None, "精车", at("08:00:00"), at("09:00:00")),
            task("s", "T2", "铣削", at("09:00:00"), at("10:00:00"))]
    refs = {"operation:r", "operation:s"}
    projected = changeovers(rows, next_operation_refs=refs, **WHOLE_DAY)
    assert projected["state"] == "partial" and projected["events"] == [] and projected["unknown_count"] == 1
    assert [(item["code"], item["row_ref"]) for item in projected["issues"]] == [("process_type_unknown", "row:p")]
    metric = build_changeover_metrics(projected)["type_changeover_count"]
    assert metric["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert (metric["total_count"], metric["unknown_count"], metric["known_count"]) == (2, 1, 1)
    # The unknown predecessor outside the scope is no member.
    assert metric["covered_operation_refs"] == sorted(refs)


def test_precomputed_changeover_archive_stores_projection_only_and_derives_metrics():
    rows = [task("a", "T1", "车削", at("08:00:00"), at("09:00:00")),
            task("b", "T2", "铣削", at("09:00:00"), at("10:00:00"))]
    occupancy = occupancy_of(rows)
    archived = _precompute_changeover_side(
        occupancy,
        {"operation:a", "operation:b"},
        instant(at("08:00:00")),
        instant(at("10:00:00")),
        available=True,
    )
    assert archived["state"] == "complete" and len(archived["events"]) == 1
    assert "projection" not in archived and "metrics" not in archived
    source = SimpleNamespace(
        computation_key=lambda key: key,
        precomputed_changeovers=lambda _key: archived,
    )
    metrics = DecisionChangeovers(source).metrics("cand-1")
    assert metrics["type_changeover_count"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert metrics["changed_machine_count"]["metric_version"] == CHANGEOVER_METRIC_VERSION
    assert metrics["type_changeover_count"]["value"] == 1
    assert metrics["changed_machine_count"]["value"] == 1


def test_auto_assign_machine_probe_order_uses_op_type_id_across_padded_and_trimmed_names(monkeypatch):
    from core.algorithm_contracts.resource_pool import ResourcePool
    from core.algorithm_runtime.owned_timeline import OwnedTimeline
    from core.algorithms.greedy import auto_assign as auto_assign_module
    from core.algorithms.greedy.scheduler import GreedyScheduler, prepare_native_schedule_inputs
    from tests._support.algo_operations import make_batch
    from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar
    from tests._support.schedule_decode import config_snapshot, required_hours_by_op_id

    padded = make_algo_op(
        id=10, batch_id="B1", seq=1, op_type_id="T1", op_type_name=" A ",
        machine_id=None, operator_id=None, setup_hours=1.0, unit_hours=0.0,
    )
    trimmed = make_algo_op(
        id=11, batch_id="B1", seq=2, op_type_id="T1", op_type_name="A",
        machine_id=None, operator_id=None, setup_hours=1.0, unit_hours=0.0,
    )
    batch = make_batch(batch_id="B1", quantity=1)
    batches = {"B1": batch}
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"T1": ("M1", "M2")},
        operators_by_machine={"M1": ("O1",), "M2": ("O1",)},
        machines_by_operator={"O1": ("M1", "M2")},
        pair_rank={("O1", "M1"): 0, ("O1", "M2"): 0},
        operator_skills=None,
    )
    scheduler = GreedyScheduler(ContinuousCalendar(), config_snapshot(auto_assign_enabled="yes"))
    preparation = prepare_native_schedule_inputs(
        {},
        scheduler=scheduler,
        operations=[padded, trimmed],
        batches=batches,
        required_hours_by_op_id=required_hours_by_op_id([padded, trimmed], batches),
        seed_results=[],
        outside_occupancies=(),
        resource_pool=pool,
        graph_ready_context=None,
    )
    state, ends = MachineTypeState(), {}
    update_machine_last_state(
        last_end_by_machine=ends,
        last_op_type_by_machine=state,
        machine_id="M1",
        start_time=datetime.fromisoformat(at("07:00:00")),
        end_time=datetime.fromisoformat(at("08:00:00")),
        op_id=1,
        op_type_id="T2",
        seed_mode=False,
    )
    update_machine_last_state(
        last_end_by_machine=ends,
        last_op_type_by_machine=state,
        machine_id="M2",
        start_time=datetime.fromisoformat(at("07:00:00")),
        end_time=datetime.fromisoformat(at("08:00:00")),
        op_id=2,
        op_type_id="T1",
        seed_mode=False,
    )
    assert dict(state) == {"M1": "T2", "M2": "T1"}

    probed_by_name = {" A ": [], "A": []}
    orig_pair_score = auto_assign_module._pair_score

    def record_probe(**kwargs):
        probed_by_name[kwargs["op"].op_type_name].append(kwargs["machine_id"])
        return orig_pair_score(**kwargs)

    monkeypatch.setattr(auto_assign_module, "_pair_score", record_probe)

    for candidate_op in (padded, trimmed):
        attempt = auto_assign_module.auto_assign_internal_resources_attempt(
            calendar=scheduler.calendar,
            fallback_counts={},
            op=candidate_op,
            batch=batch,
            batch_progress={},
            machine_timeline=OwnedTimeline(),
            operator_timeline=OwnedTimeline(),
            base_time=datetime.fromisoformat(at("08:00:00")),
            end_dt_exclusive=None,
            machine_downtimes=None,
            resource_pool=pool,
            last_op_type_by_machine=state,
            machine_busy_hours={},
            operator_busy_hours={},
            resource_preparation=preparation,
            overlap_reuse=None,
            score_cache=None,
        )
        assert (attempt.machine_id, attempt.operator_id) == ("M2", "O1")

    assert probed_by_name[" A "] == ["M2", "M1"]
    assert probed_by_name["A"] == ["M2", "M1"]
