"""Control chains follow captured joins and retain zero-duration route stages.

Every case goes through the public ``build_gantt_graph`` and the real aps-solver gantt projection: process relations
are keyed by permanent operation refs, the chain comes back as ``critical_task_refs`` and ``critical_edges``."""

from datetime import datetime

import pytest

from core.services.workbench.facts.gantt_graph import build_gantt_graph


def _at(clock):
    return datetime.fromisoformat("2026-10-12T" + clock)


def task(key, start, end, *, batch_id, sequence, machine=None, operator=None, segments=None, **values):
    start_dt, end_dt = _at(start), _at(end)
    if segments is None:
        resource_segments = () if start_dt == end_dt else ((start_dt, end_dt, machine, operator),)
    else:
        resource_segments = tuple((_at(seg_start), _at(seg_end), mach, op) for seg_start, seg_end, mach, op in segments)
    item = {
        "task_ref": key,
        "operation_ref": "op-" + key,
        "batch_id": batch_id,
        "sequence": sequence,
        "process_label": key,
        "start": start_dt.isoformat(),
        "end": end_dt.isoformat(),
        "resource_segments": resource_segments,
        **values,
    }
    return item, (start_dt, end_dt)


def critical_chain(tasks, relations):
    operators = {
        op: {"status": "active", "max_concurrent_machines": 1}
        for item, _ in tasks
        for _s, _e, _m, op in item["resource_segments"]
        if op is not None and op != ""
    }
    graph = build_gantt_graph(
        [item for item, _ in tasks],
        relations,
        scope="full_plan",
        task_intervals={item["task_ref"]: interval for item, interval in tasks},
        operators=operators,
    )
    return graph["critical_task_refs"], graph["critical_edges"]


def edge(source, target, edge_type, **segments):
    return {"from_task_ref": source, "to_task_ref": target, "edge_type": edge_type, **segments}


def test_explicit_join_follows_later_branch_and_preserves_point_stages():
    tasks = [
        task("fast-start", "08:00", "08:00", batch_id="B1", sequence=1),
        task("fast", "08:00", "09:00", batch_id="B1", sequence=2),
        task("slow-start", "08:00", "08:00", batch_id="B2", sequence=1),
        task("slow", "08:00", "10:00", batch_id="B2", sequence=2, machine="M1"),
        task("join", "10:00", "11:00", batch_id="B1", sequence=3, machine="M1"),
        task("gate", "11:00", "11:00", batch_id="B1", sequence=4),
        task("finish", "11:00", "11:00", batch_id="B1", sequence=5),
    ]
    relations = {
        "op-fast-start": [],
        "op-fast": ["op-fast-start"],
        "op-slow-start": [],
        "op-slow": ["op-slow-start"],
        "op-join": ["op-fast"],
        "op-gate": ["op-join"],
        "op-finish": ["op-gate"],
    }
    assert critical_chain(tasks, relations) == (
        ["slow-start", "slow", "join", "gate", "finish"],
        [
            edge("slow-start", "slow", "process"),
            edge("slow", "join", "machine"),
            edge("join", "gate", "process"),
            edge("gate", "finish", "process"),
        ],
    )


@pytest.mark.parametrize("resource,edge_type", [("machine", "machine"), ("operator", "operator")])
def test_resource_can_control_start_after_the_process_predecessor_finishes(resource, edge_type):
    tasks = [
        task("process", "08:00", "09:00", batch_id="B1", sequence=1),
        task("resource", "08:00", "10:00", batch_id="B2", sequence=1, **{resource: "R"}),
        task("target", "10:00", "11:00", batch_id="B1", sequence=2, **{resource: "R"}),
    ]
    relations = {"op-process": [], "op-resource": [], "op-target": ["op-process"]}
    assert critical_chain(tasks, relations) == (["resource", "target"], [edge("resource", "target", edge_type)])


@pytest.mark.parametrize(
    "proc_op_ref,mach_op_ref,winner_key,winner_edge",
    [
        ("operation-b", "operation-a", "candidate-proc", "process"),
        ("operation-a", "operation-b", "candidate-mach", "machine"),
    ],
)
def test_equal_time_selection_uses_permanent_operation_identity_after_adoption(
    proc_op_ref, mach_op_ref, winner_key, winner_edge
):
    tasks = [
        task("candidate-proc", "08:00", "09:00", batch_id="B1", sequence=1, operation_ref=proc_op_ref),
        task("candidate-mach", "08:00", "09:00", batch_id="B2", sequence=1, machine="M1", operation_ref=mach_op_ref),
        task("candidate-end", "09:00", "10:00", batch_id="B1", sequence=2, machine="M1", operation_ref="operation-end"),
    ]
    relations = {proc_op_ref: [], mach_op_ref: [], "operation-end": [proc_op_ref]}
    before = critical_chain(tasks, relations)
    assert before == ([winner_key, "candidate-end"], [edge(winner_key, "candidate-end", winner_edge)])
    renamed = {"candidate-proc": "adopted-z", "candidate-mach": "adopted-a", "candidate-end": "adopted-end"}
    after = critical_chain(
        [(dict(item, task_ref=renamed[item["task_ref"]]), interval) for item, interval in reversed(tasks)],
        relations,
    )
    assert after == ([renamed[winner_key], "adopted-end"], [edge(renamed[winner_key], "adopted-end", winner_edge)])


def test_point_operation_does_not_interrupt_or_create_resource_occupancy():
    tasks = [
        task("occupied", "08:00", "10:00", batch_id="B1", sequence=1, machine="M"),
        task("point", "09:00", "09:00", batch_id="B2", sequence=1, machine="M"),
        task("next", "10:00", "11:00", batch_id="B3", sequence=1, machine="M"),
    ]
    relations = {"op-occupied": [], "op-point": [], "op-next": []}
    assert critical_chain(tasks, relations) == (["occupied", "next"], [edge("occupied", "next", "machine")])


def test_critical_chain_preserves_padded_identities_without_spurious_predecessors():
    tasks = [
        task("padded", "08:00", "10:00", batch_id="B1", sequence=1, machine=" M1 ", operator=" O1 "),
        task("clean", "10:00", "11:00", batch_id="B2", sequence=1, machine="M1", operator="O1"),
    ]
    assert critical_chain(tasks, {"op-padded": [], "op-clean": []}) == (["clean"], [])


def test_multi_segment_resource_edges_carry_zero_based_segment_indices_and_respect_causality():
    seed = task(
        "seed",
        "08:00",
        "12:00",
        batch_id="B1",
        sequence=1,
        segments=[("08:00", "10:00", "M1", "O1"), ("10:00", "12:00", "M2", "O2")],
    )
    m1_chain = critical_chain(
        [seed, task("after-m1", "10:00", "13:00", batch_id="B2", sequence=1, machine="M1", operator="O3")],
        {"op-seed": [], "op-after-m1": []},
    )
    assert m1_chain == (["seed", "after-m1"], [edge("seed", "after-m1", "machine", from_segment=0)])

    m2_target = task(
        "after-m2",
        "11:00",
        "14:00",
        batch_id="B2",
        sequence=1,
        segments=[("11:00", "12:00", "M3", "O3"), ("12:00", "14:00", "M2", "O3")],
    )
    m2_chain = critical_chain([seed, m2_target], {"op-seed": [], "op-after-m2": []})
    assert m2_chain == (["seed", "after-m2"], [edge("seed", "after-m2", "machine", from_segment=1, to_segment=1)])

    # Process edges connect whole operations and omit segment keys even when endpoints are multi-segment.
    proc_chain = critical_chain(
        [
            seed,
            task(
                "proc-next",
                "12:00",
                "13:00",
                batch_id="B1",
                sequence=2,
                segments=[("12:00", "12:30", "M3", "O3"), ("12:30", "13:00", "M4", "O4")],
            ),
        ],
        {"op-seed": [], "op-proc-next": ["op-seed"]},
    )
    assert proc_chain == (["seed", "proc-next"], [edge("seed", "proc-next", "process")])

    # Shift-swap at 10:00 (X: M1->M2, Y: M2->M1) must never cycle through a later segment of the predecessor.
    swap_x = task(
        "swap-x",
        "08:00",
        "12:00",
        batch_id="B1",
        sequence=1,
        segments=[("08:00", "10:00", "M1", "O1"), ("10:00", "12:00", "M2", "O2")],
    )
    swap_y = task(
        "swap-y",
        "08:00",
        "12:00",
        batch_id="B2",
        sequence=1,
        segments=[("08:00", "10:00", "M2", "O3"), ("10:00", "12:00", "M1", "O4")],
    )
    swap_chain = critical_chain([swap_x, swap_y], {"op-swap-x": [], "op-swap-y": []})
    assert swap_chain == (["swap-x", "swap-y"], [edge("swap-x", "swap-y", "machine", from_segment=0, to_segment=1)])


def test_parallel_resource_occupancy_links_following_task_to_latest_released_segment():
    # 同操作员并发实占：A（08:00-12:00）与短段 B（09:00-10:00）重叠，12:00 开始的 C 必须连向最晚释放的 A 而非 B。
    tasks = [
        task("long-a", "08:00", "12:00", batch_id="B1", sequence=1, machine="M1", operator="O1"),
        task("short-b", "09:00", "10:00", batch_id="B2", sequence=1, machine="M2", operator="O1"),
        task("next-c", "12:00", "13:00", batch_id="B3", sequence=1, machine="M3", operator="O1"),
    ]
    chain = critical_chain(tasks, {"op-long-a": [], "op-short-b": [], "op-next-c": []})
    assert chain == (["long-a", "next-c"], [edge("long-a", "next-c", "operator")])

    # 多段任务后段（12:00-13:00）遇到自身更晚释放前段（08:00-11:30）时，须退选不同节点的最晚释放段 B（09:00-11:00）。
    multi_a = task(
        "multi-a",
        "08:00",
        "13:00",
        batch_id="B1",
        sequence=1,
        segments=[("08:00", "11:30", "M1", "O1"), ("12:00", "13:00", "M2", "O1")],
    )
    peer_b = task("peer-b", "09:00", "11:00", batch_id="B2", sequence=1, machine="M3", operator="O1")
    peer_chain = critical_chain([multi_a, peer_b], {"op-multi-a": [], "op-peer-b": []})
    assert peer_chain == (["peer-b", "multi-a"], [edge("peer-b", "multi-a", "operator", to_segment=1)])
