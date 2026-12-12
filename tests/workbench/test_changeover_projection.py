"""Actual type identity, full-sequence predecessors and incomplete event facts."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

from core.algorithm_contracts.changeover_events import (
    CHANGEOVER_METRIC_VERSION,
    ChangeoverArrangement,
    count_known_changeovers,
    scan_changeovers,
)
from core.algorithm_runtime.resource_quality import MachineTypeState, slot_changeover_penalty
from core.algorithm_runtime.run_state import ScheduleRunState
from core.algorithm_runtime.runtime_state import update_machine_last_state
from core.algorithms.greedy.internal_operation import _build_internal_result
from core.models.content import read_stored_json
from core.services.capacity.plan_calendar_intervals import instant
from core.services.scheduler.run.baseline_retention_seeds import (
    FREEZE_WINDOW_SEED_SOURCE,
    materialize_baseline_retention_seeds,
)
from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_result_item
from core.services.workbench.facts.changeovers import (
    EMPTY_ACTUAL_BACKGROUND,
    ActualBackground,
    SideOccupancy,
    encode_actual_background,
    encode_side_occupancy,
    side_changeover_arrangements,
)
from core.services.workbench.facts.decision_metrics import metric_definitions, metric_delta
from core.services.workbench.facts.decision_read_models import (
    build_changeover_metrics,
    build_segments_by_row,
    expand_resource_tasks,
)
from core.services.workbench.run.decision_changeovers import DecisionChangeovers
from core.services.workbench.run.decision_source import DecisionSource
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from tests._support.algo_operations import make_algo_op

DAY = "2026-09-09"
MACHINE = {"ref": "machine:one", "label": "归档设备"}


def at(hour):
    return DAY + "T" + hour


# Every row of these cases starts on DAY: its whole day covers each row's machine time.
WHOLE_DAY = {"start": instant(at("00:00:00")), "end": instant("2026-09-10T00:00:00")}


def task(ref, type_ref, label, start, end, **values):
    return {"row_ref": "row:" + ref, "operation_ref": "operation:" + ref, "batch_ref": "batch:" + ref,
            "batch_label": "B-" + ref, "process_label": "工序 " + ref, "source": "internal", "machine": MACHINE,
            "operator": None, "process_type_ref": type_ref, "process_type_label": label, "start": start, "end": end,
            "retention_reason": "none", **values}


def intervals_of(rows):
    return {row["row_ref"]: (instant(row["start"]), instant(row["end"])) for row in rows}


def occupancy_of(rows, actual=None):
    """The rows' resource occupancy rows and intervals, as every changeover reader builds them."""
    occupancy, intervals, _ = expand_resource_tasks(rows, build_segments_by_row(rows, intervals_of(rows), actual or {}))
    return occupancy, intervals


def stored(value):
    """``value`` as the read model stores and reads it back."""
    return read_stored_json(canonical_json(value), dict)


def saved_side(rows, actual=None, background=(), entries=()):
    """The rows' saved compact occupancy (``encode_side_occupancy``) as a decision read decodes it; ``entries`` of the
    run's ``background`` precede its changeovers."""
    occupancy, intervals = occupancy_of(rows, actual)
    return SideOccupancy(stored(encode_side_occupancy(occupancy, intervals, intervals_of(rows), background, entries)))


def decision_source(sides, subjects, *, start, end, available=True, background=EMPTY_ACTUAL_BACKGROUND):
    """A decision read of the saved ``sides`` by computation key under the window ``[start, end)``: changeovers read
    through ``DecisionSource.changeover_scan``; a reference side is available unless ``available`` is false."""
    source = SimpleNamespace(
        computation_key=lambda key: key, baseline={"state": "available" if available else "selection_required"},
        operation_refs=frozenset(subjects), selected_ref="candidate", window_bounds=(start, end),
        side_occupancy=sides.__getitem__, actual_background=background, _changeover_sequences={})
    for name in ("arrangement_available", "_changeover_sequence", "changeover_scan"):
        setattr(source, name, getattr(DecisionSource, name).__get__(source))
    return source


def scan(rows, actual=None, *, start, end, next_operation_refs=None):
    """The rows' changeover scan from their saved side; every row's operation is in scope unless a case names its own
    ``next_operation_refs``, as each production reader passes its scope."""
    subjects = {row["operation_ref"] for row in rows} if next_operation_refs is None else next_operation_refs
    return decision_source({"candidate": saved_side(rows, actual)}, subjects, start=start, end=end).changeover_scan(
        "candidate")


def changeovers(rows, actual=None, **values):
    """The scan's details, as event details show them and the decision read model archives them."""
    return scan(rows, actual, **values).details()


def physical(machine, ref, low, high):
    """One physical occupancy the scan consulted (``ChangeoverPhysicalKey``)."""
    return machine, "operation:" + ref, instant(at(low)), instant(at(high))


def decision_summary(reference, candidate, subjects):
    """The decision's changeover summary of two sides under the fixed window 08:00-10:00 (``DecisionChangeovers``)."""
    sides = {"reference": saved_side(reference), "candidate": saved_side(candidate)}
    source = decision_source(sides, subjects, start=instant(at("08:00:00")), end=instant(at("10:00:00")))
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
    seeds = materialize_baseline_retention_seeds(
        {2, 3},
        plan_rows={
            index + 1: {
                "machine_id": "M1",
                "operator_id": "O1",
                "start_us": datetime_to_us(datetime.fromisoformat(rows[index]["start"])),
                "end_us": datetime_to_us(datetime.fromisoformat(rows[index]["end"])),
            }
            for index in (1, 2)
        },
        op_by_id={op.id: op for op in operations},
        seed_source=FREEZE_WINDOW_SEED_SOURCE,
    )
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
    window = scan(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")),
                  next_operation_refs={"operation:inside", "operation:right"})
    result = window.details()
    assert result["count"] == 1 and len(result["events"]) == 1
    # The scan consulted the member and its predecessor ending exactly at the window's start, not the later work.
    assert window.consulted_keys == {physical(MACHINE["ref"], "before", "07:00:00", "08:00:00"),
                                     physical(MACHINE["ref"], "inside", "08:00:00", "09:00:00")}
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
    blocked = scan(rows, start=instant(at("08:00:00")), end=instant(at("10:00:00")),
                   next_operation_refs={"operation:later"})
    projected = blocked.details()
    assert projected["state"] == "partial" and projected["count"] is None and projected["covered_operation_refs"] == []
    assert projected["unknown_count"] == 1
    assert [(item["code"], item["row_ref"]) for item in projected["issues"]] == [("resource_identity_unknown", "row:unplaced")]
    assert blocked.consulted_keys == {physical(None, "unplaced", "06:00:00", "07:00:00")}
    metric = build_changeover_metrics(blocked.summary())["type_changeover_count"]
    assert (metric["value"], metric["total_count"], metric["unknown_count"], metric["known_count"]) == (None, 1, 1, 0)


def test_operation_report_segments_keep_raw_rows_without_self_conflicts():
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("a", "T1", "车削", at("08:00:00"), at("11:00:00"), retention_reason="report_protected"),
            task("b", "T2", "铣削", at("11:00:00"), at("12:00:00"))]
    # One operation's two back-to-back reports.
    actual = {
        "row:a": (
            (instant(at("08:00:00")), instant(at("09:30:00")), MACHINE, operator),
            (instant(at("09:30:00")), instant(at("11:00:00")), MACHINE, operator),
        )
    }
    normal = scan(rows, actual, **WHOLE_DAY)
    events = normal.details()["events"]
    assert normal.count == 1 and normal.conflict is False and normal.reason is None
    assert events[0]["previous_row_ref"] == "row:a" and events[0]["previous_segment_index"] == 1
    rows[-1]["start"] = at("10:30:00")
    conflicting = changeovers(rows, actual, **WHOLE_DAY)
    assert conflicting["state"] == "partial" and conflicting["count"] is None
    assert conflicting["known_count"] == 1 and conflicting["conflict"] is True and conflicting["conflict_count"] == 1
    assert conflicting["events"][0]["overlap"] is True and conflicting["events"][0]["state"] == "partial"


def test_reservation_and_its_report_sharing_one_occupancy_are_one_conflict_witness():
    """A reservation and the one report later recorded over it on the same machine at 11:00-14:00 overlap another
    operation's 10:00-13:00 once: the count, the affected state and the conflict details read one physical witness."""
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("other", "T1", "车削", at("10:00:00"), at("13:00:00")),
            task("held", "T2", "铣削", at("11:00:00"), at("14:00:00"))]
    actual = {"row:held": ((instant(at("11:00:00")), instant(at("14:00:00")), MACHINE, operator),)}
    projected = scan(rows, actual, **WHOLE_DAY)
    details = projected.details()
    conflicts = [item for item in details["issues"] if item["code"] == "arrangement_conflict"]
    assert projected.conflict_count == details["conflict_count"] == len(conflicts) == 1
    assert (conflicts[0]["previous_operation_ref"], conflicts[0]["next_operation_ref"]) == ("operation:other", "operation:held")
    assert projected.state == "partial" and projected.count is None and projected.known_count == 1
    assert [event["conflict"] for event in details["events"]] == [True] and projected.unknown_count == 2
    assert projected.reason == conflicts[0]["message"]
    assert projected.consulted_keys == {physical(MACHINE["ref"], "other", "10:00:00", "13:00:00"),
                                        physical(MACHINE["ref"], "held", "11:00:00", "14:00:00")}


def test_same_type_overlaps_name_each_pair_of_arrangements_with_their_times():
    operator = {"ref": "operator:one", "label": "归档人员"}
    # One arrangement 08:30-16:00 covers another operation's two reported segments of the same type on its machine.
    rows = [task("plan", "T1", "车削", at("08:30:00"), at("16:00:00")),
            task("done", "T1", "车削", at("09:00:00"), at("15:00:00"), retention_reason="report_protected")]
    spans = (("09:00:00", "10:00:00"), ("14:00:00", "15:00:00"))
    actual = {"row:done": tuple((instant(at(low)), instant(at(high)), MACHINE, operator) for low, high in spans)}
    overlapping = scan(rows, actual, **WHOLE_DAY)
    projected = overlapping.details()
    assert (projected["conflict_count"], projected["events"]) == (2, [])
    issues = projected["issues"]
    assert len(issues) == 2 and issues[0] != issues[1]
    # The one-line reason under the unknown count names the kind of issue once.
    assert overlapping.reason == issues[0]["message"]
    for item, (low, high) in zip(issues, spans):
        assert (item["code"], item["machine_ref"], item["machine_label"]) == ("arrangement_conflict", MACHINE["ref"], MACHINE["label"])
        assert tuple(item["previous_" + field] for field in ("operation_ref", "row_ref", "start", "end")) == (
            "operation:plan", "row:plan", at("08:30:00"), at("16:00:00"))
        assert tuple(item["next_" + field] for field in ("operation_ref", "row_ref", "start", "end")) == (
            "operation:done", "row:done", at(low), at(high))
    # Voiding the morning segment renumbers the afternoon one; its business identity stays.
    rest, = changeovers(rows, {"row:done": actual["row:done"][1:]}, **WHOLE_DAY)["issues"]
    assert (rest["next_segment_index"], issues[1]["next_segment_index"]) == (0, 1)
    assert {name: value for name, value in rest.items() if "segment_index" not in name} == {
        name: value for name, value in issues[1].items() if "segment_index" not in name}


def test_outside_window_conflicting_predecessor_does_not_steal_known_window_member():
    machine_two = {"ref": "machine:two", "label": "二号设备"}
    rows = [
        task("pre", "T1", "车削", at("07:00:00"), at("08:30:00")),
        task("in_m1", "T2", "铣削", at("08:00:00"), at("09:00:00")),
        task("in_m2", "T1", "车削", at("08:00:00"), at("09:00:00"), machine=machine_two),
    ]
    refs = {row["operation_ref"] for row in rows}
    window = {"start": instant(at("08:00:00")), "end": instant(at("10:00:00"))}
    projected = changeovers(rows, next_operation_refs=refs, **window)
    assert projected["state"] == "partial" and projected["count"] is None
    assert projected["covered_operation_refs"] == ["operation:in_m1", "operation:in_m2"]
    assert projected["unknown_count"] == 1
    metric = build_changeover_metrics(scan(rows, next_operation_refs=refs, **window).summary())["type_changeover_count"]
    assert (metric["total_count"], metric["unknown_count"], metric["known_count"]) == (2, 1, 1)
    # A counted conflict's far end is consulted even when it neither is a member nor precedes one.
    late = [task("x", "T1", "车削", at("06:00:00"), at("09:00:00")), task("y", "T2", "铣削", at("07:00:00"), at("08:00:00")),
            task("z", "T1", "车削", at("09:30:00"), at("10:00:00"))]
    late_scan = scan(late, start=instant(at("09:00:00")), end=instant(at("10:00:00")), next_operation_refs={"operation:z"})
    assert late_scan.conflict_count == 1 and late_scan.consulted_keys == {
        physical(MACHINE["ref"], "x", "06:00:00", "09:00:00"), physical(MACHINE["ref"], "y", "07:00:00", "08:00:00"),
        physical(MACHINE["ref"], "z", "09:30:00", "10:00:00")}


def test_missing_type_is_a_barrier_and_missing_work_is_unavailable():
    rows = [task("a", "T1", "车削", at("08:00:00"), at("09:00:00")),
            task("missing", None, "精车", at("09:00:00"), at("10:00:00")),
            task("c", "T2", "铣削", at("10:00:00"), at("11:00:00"))]
    result = changeovers(rows, **WHOLE_DAY)
    assert result["count"] is None and result["known_count"] == 0 and result["events"] == []
    # The missing type leaves both its own changeover and the next operation's unknown.
    assert result["unknown_count"] == 2 and result["issues"][0]["code"] == "process_type_unknown"
    unavailable = decision_source({"reference": saved_side([])}, set(), available=False, **WHOLE_DAY).changeover_scan(
        "reference")
    missing_source = unavailable.details()
    assert missing_source["count"] is missing_source["known_count"] is None and missing_source["state"] == "unavailable"
    assert missing_source["unknown_count"] == 1 and missing_source["covered_operation_refs"] == []
    assert unavailable.reason == missing_source["issues"][0]["message"] and unavailable.consulted_keys == frozenset()
    known_empty = scan([], **WHOLE_DAY)
    assert known_empty.count == known_empty.known_count == 0 and known_empty.state == "complete"
    assert known_empty.reason is None
    # 计数的原因分开两种未知：没有保存安排与事件明细同一句；有已知序列但缺工种身份是序列缺项。
    for projected, expected in ((unavailable.summary(), missing_source["issues"][0]), (missing_source, missing_source["issues"][0]),
                                (result, {"code": "changeover_sequence_incomplete",
                                          "message": "部分实际设备序列缺少工种身份、时间或存在重叠，切换统计保留已知小计。"}),
                                (known_empty.summary(), None)):
        assert {item["reason"] == expected for item in build_changeover_metrics(projected).values()} == {True}


def test_unknown_work_counts_permanent_operations_not_conflicting_segments():
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("n", "T1", "车削", at("06:00:00"), at("07:00:00")),
            task("a", "T2", "铣削", at("08:00:00"), at("12:00:00"), retention_reason="report_protected"),
            task("b", "T3", "磨削", at("08:30:00"), at("12:30:00"), retention_reason="report_protected")]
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


def test_saved_sequences_read_every_window_as_one_scan_built_for_it():
    """A side's saved changeover sequences, preceded by the run's historical work it holds no row of, read any window
    as one scan of the whole arrangement built for that window does: counts, events, issues and consulted segments."""
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("a", "T1", "车削", at("06:00:00"), at("07:00:00")),
            task("b", "T2", "铣削", at("08:00:00"), at("09:00:00")),
            task("c", "T1", "车削", at("09:00:00"), at("11:00:00"), retention_reason="report_protected"),
            task("d", None, "精车", at("11:00:00"), at("11:30:00")),
            task("e", "T2", "铣削", at("11:30:00"), at("12:30:00")),
            task("unplaced", "T1", "车削", at("12:00:00"), at("13:00:00"), machine=None)]
    actual = {"row:c": tuple((instant(at(low)), instant(at(high)), MACHINE, operator)
                             for low, high in (("09:00:00", "10:00:00"), ("10:15:00", "11:00:00")))}
    done = {"operation_ref": "operation:done", "batch_ref": "batch:done", "batch_label": "B-done",
            "process_label": "工序 done", "process_type_ref": "T3", "process_type_label": "磨削"}
    facts = SimpleNamespace(operation=lambda ref, op_id=None: ref, base_operation_labels=lambda ref, _operation: done)
    background = [ChangeoverArrangement(
        machine_ref=MACHINE["ref"], machine_label=MACHINE["label"], operation_ref="operation:done", row_ref=None,
        segment_index=0, type_ref="T3", type_label="磨削", start=instant(at("05:00:00")), end=instant(at("06:00:00")),
        source="internal", sort_key=("operation:done", "", 0))]
    saved = saved_side(rows, actual, background, [0])
    history = ActualBackground(stored(encode_actual_background(facts, background)))
    assert history.labels("operation:done") == done
    occupancy, intervals = occupancy_of(rows, actual)
    arrangements = side_changeover_arrangements(occupancy, intervals) + background
    subjects = {row["operation_ref"] for row in rows} - {"operation:e"}
    for low, high in (("00:00:00", "23:00:00"), ("06:00:00", "07:00:00"), ("07:00:00", "10:00:00"),
                      ("09:30:00", "10:30:00"), ("11:00:00", "12:00:00"), ("12:00:00", "14:00:00")):
        window = {"start": instant(at(low)), "end": instant(at(high))}
        source = decision_source({"candidate": saved}, subjects, background=history, **window)
        read, built = source.changeover_scan("candidate"), scan_changeovers(arrangements, next_operation_refs=subjects, **window)
        assert read.details() == built.details(), (low, high)
        assert read.consulted_keys == built.consulted_keys, (low, high)
        assert (read.consulted_row_actuals, read.consulted_background) == (built.consulted_row_actuals,
                                                                           built.consulted_background), (low, high)
    # 窗口 06:00–07:00 的成员 a 前序是候选没有排程行的历史完工：事件明细显示运行保存的那道工序标签。
    source = decision_source({"candidate": saved}, subjects, background=history, start=instant(at("06:00:00")),
                             end=instant(at("07:00:00")))
    changeovers = DecisionChangeovers(source)
    metrics = changeovers.metrics("candidate")
    assert {name: (item["value"], item["metric_version"]) for name, item in metrics.items()} == {
        "type_changeover_count": (1, CHANGEOVER_METRIC_VERSION), "changed_machine_count": (1, CHANGEOVER_METRIC_VERSION)}
    event, = changeovers.impacts({"event_side": "selected", "machine_ref": None, "sort": "next_start", "order": "asc"})
    assert (event["previous"], event["next"]["operation_ref"]) == ({
        "operation_ref": "operation:done", "batch_ref": "batch:done", "batch_label": "B-done",
        "process_label": "工序 done", "type_ref": "T3", "type_label": "磨削"}, "operation:a")
    assert event["previous_row_ref"] is None and event["predecessor_outside_window"] is True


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
        historical_occupancies=(),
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
