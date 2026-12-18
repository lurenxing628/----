"""Actual type identity, full-sequence predecessors and incomplete event facts."""

from types import SimpleNamespace

from core.models.workbench_changeover import CHANGEOVER_METRIC_VERSION, ChangeoverArrangement
from core.services.workbench.facts.changeover_scans import (
    UNAVAILABLE_CHANGEOVER_SCAN,
    ChangeoverScans,
    changeover_input,
)
from core.services.workbench.facts.changeovers import (
    ActualBackground,
    background_entries_outside,
    encode_actual_background,
)
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_definitions, metric_delta
from core.services.workbench.facts.decision_read_models import build_changeover_metrics
from tests._support.changeover_scan import (
    MACHINE,
    WHOLE_DAY,
    at,
    changeovers,
    instant,
    saved_side,
    scan,
    stored,
    task,
)


def physical(machine, ref, low, high):
    """One physical occupancy the scan consulted (``ChangeoverPhysicalKey``)."""
    return machine, "operation:" + ref, instant(at(low)), instant(at(high))


def changeover_delta(reference, candidate, subjects):
    """The decision's changeover count difference of two sides under the fixed window 08:00-10:00, as its public
    summary compares them (``DecisionChangeovers.public_summary``)."""
    window = {"start": instant(at("08:00:00")), "end": instant(at("10:00:00"))}
    before, after = (build_changeover_metrics(scan(rows, next_operation_refs=subjects, **window).summary())
                     for rows in (reference, candidate))
    key = "type_changeover_count"
    return metric_delta(METRIC_DEFINITIONS_BY_KEY[key], after[key], before[key])


def test_actual_type_identity_drives_shared_events():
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
    difference = changeover_delta(rows, rows[2:], {"operation:inside", "operation:right"})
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
                       changeover_delta(first, second, subjects)):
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
    unavailable = UNAVAILABLE_CHANGEOVER_SCAN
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


def test_saved_side_with_run_background_reads_every_window_from_one_input():
    """A side's saved occupancy, followed by the run's historical work it holds no row of, is one input every window
    scans: its saved columns are the arrangements it materializes, and only a window starting at the side's first
    member reads that background as the member's predecessor."""
    operator = {"ref": "operator:one", "label": "归档人员"}
    rows = [task("a", "T1", "车削", at("06:00:00"), at("07:00:00")),
            task("b", "T2", "铣削", at("08:00:00"), at("09:00:00")),
            task("c", "T1", "车削", at("09:00:00"), at("11:00:00"), retention_reason="report_protected"),
            task("d", None, "精车", at("11:00:00"), at("11:30:00")),
            task("e", "T2", "铣削", at("11:30:00"), at("12:30:00")),
            task("unplaced", "T1", "车削", at("12:00:00"), at("13:00:00"), machine=None)]
    machine_two = {"ref": "machine:two", "label": "二号设备"}
    actual = {"row:c": tuple((instant(at(low)), instant(at(high)), MACHINE, operator)
                             for low, high in (("09:00:00", "10:00:00"), ("10:15:00", "11:00:00")))}
    labels = {ref: {"operation_ref": "operation:" + ref, "batch_ref": "batch:" + ref, "batch_label": "B-" + ref,
                    "process_label": "工序 " + ref, "process_type_ref": type_ref, "process_type_label": label}
              for ref, type_ref, label in (("c", "T1", "车削"), ("done", "T3", "磨削"), ("legacy", "T2", "铣削"))}
    facts = SimpleNamespace(operation=lambda ref, op_id=None: ref,
                            base_operation_labels=lambda ref, _operation: labels[ref.split(":")[1]])
    # 运行的有效历史直接按占用段编码：点工序没有占用段，不进背景；这一侧排了 c 的行，背景里 c 的两段（条目 0、1）
    # 不归它，它只存 done 与 legacy 的条目 2、3。
    encoded = encode_actual_background(facts, {
        "operation:c": actual["row:c"],
        "operation:done": ((instant(at("05:00:00")), instant(at("06:00:00")), MACHINE, operator),),
        "operation:legacy": ((instant(at("07:00:00")), instant(at("08:00:00")), machine_two, operator),),
        "operation:point": ()})
    assert encoded["operations"]["operation_ref"] == ["operation:c", "operation:done", "operation:legacy"]
    entries = background_entries_outside(encoded, {row["operation_ref"] for row in rows})
    assert entries == [2, 3]
    history = ActualBackground(stored(encoded))
    assert history.labels("operation:done") == labels["done"]
    side = saved_side(rows, actual, entries)
    columns = side.changeover_input(history)
    materialized = changeover_input([columns.arrangement(index) for index in range(len(columns.start_us))])
    # 本侧 7 个占用段之后依次是条目 2、3：第 i 个背景位置物化的是它保存的条目，不是背景的第 i 条。
    assert len(columns.start_us) == 9 and [columns.arrangement(7), columns.arrangement(8)] == [
        ChangeoverArrangement(
            machine_ref=MACHINE["ref"], machine_label=MACHINE["label"], operation_ref="operation:done", row_ref=None,
            segment_index=0, type_ref="T3", type_label="磨削", start=instant(at("05:00:00")),
            end=instant(at("06:00:00")), sort_key=("operation:done", "", 0)),
        ChangeoverArrangement(
            machine_ref=machine_two["ref"], machine_label=machine_two["label"], operation_ref="operation:legacy",
            row_ref=None, segment_index=0, type_ref="T2", type_label="铣削", start=instant(at("07:00:00")),
            end=instant(at("08:00:00")), sort_key=("operation:legacy", "", 0))]
    assert columns[:-1] == materialized[:-1]
    subjects = {row["operation_ref"] for row in rows} - {"operation:e"}
    expected = {("00:00:00", "23:00:00"): ("partial", 0, True), ("06:00:00", "07:00:00"): ("complete", 1, True),
                ("07:00:00", "10:00:00"): ("complete", 2, False), ("09:30:00", "10:30:00"): ("complete", 0, False),
                ("11:00:00", "12:00:00"): ("partial", 0, False), ("12:00:00", "14:00:00"): ("partial", 0, False)}
    # 同一请求的各个窗口登记在一个批量器里：这一侧的列只读出一次，各窗口共用它。
    loads = []

    def load():
        loads.append(side)
        return side.changeover_input(history)

    scans = ChangeoverScans()
    handles = {window: scans.register("candidate", load, scope=side.operation_refs & subjects,
                                      window=(instant(at(window[0])), instant(at(window[1])))) for window in expected}
    for window, (state, known, read_background) in expected.items():
        projected = scans.scan(handles[window])
        assert (projected.state, projected.known_count, projected.consulted_background) == (state, known, read_background), window
    assert len(loads) == 1
    # 窗口 06:00–07:00 的成员 a 前序是候选没有排程行的历史完工（背景条目 2）：事件指名那道工序、它的设备、工种与实占段，
    # 不指名任何行。
    first = scans.scan(handles["06:00:00", "07:00:00"])
    assert {name: (item["value"], item["metric_version"]) for name, item in build_changeover_metrics(first.summary()).items()} == {
        "type_changeover_count": (1, CHANGEOVER_METRIC_VERSION), "changed_machine_count": (1, CHANGEOVER_METRIC_VERSION)}
    assert first.events() == [{
        "machine_ref": MACHINE["ref"], "machine_label": MACHINE["label"],
        "previous_operation_ref": "operation:done", "next_operation_ref": "operation:a",
        "previous_row_ref": None, "next_row_ref": "row:a", "previous_segment_index": 0, "next_segment_index": None,
        "previous_display_segment_index": None, "next_display_segment_index": None,
        "previous_start": at("05:00:00"), "previous_end": at("06:00:00"),
        "next_start": at("06:00:00"), "next_end": at("07:00:00"),
        "previous_type_ref": "T3", "next_type_ref": "T1", "previous_type": "磨削", "next_type": "车削",
        "sequence": 1, "overlap": False, "conflict": False, "state": "complete"}]
    assert first.consulted_keys == {physical(MACHINE["ref"], "done", "05:00:00", "06:00:00"),
                                    physical(MACHINE["ref"], "a", "06:00:00", "07:00:00")}
