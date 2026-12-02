"""Control chains follow captured joins and retain zero-duration route stages."""

from datetime import datetime

import pytest

from core.services.scheduler.gantt.critical_chain import compute_critical_chain_from_dependencies


def task(key, start, end, *, segments=None, **values):
    start_dt = datetime.fromisoformat("2026-10-12T" + start)
    end_dt = datetime.fromisoformat("2026-10-12T" + end)
    if segments is None:
        resource_segments = (
            ()
            if start_dt == end_dt
            else ((start_dt, end_dt, values.get("machine_ref"), values.get("operator_ref")),)
        )
    else:
        resource_segments = tuple(
            (
                datetime.fromisoformat("2026-10-12T" + seg_start),
                datetime.fromisoformat("2026-10-12T" + seg_end),
                mach,
                op,
            )
            for seg_start, seg_end, mach, op in segments
        )
    return (
        {"task_ref": key, "operation_ref": "op-" + key, "resource_segments": resource_segments, **values},
        (start_dt, end_dt),
    )


def critical_chain(tasks, previous):
    return compute_critical_chain_from_dependencies(
        [item for item, _ in tasks], previous,
        task_intervals={item["task_ref"]: interval for item, interval in tasks},
    )


def test_explicit_join_follows_later_branch_and_preserves_point_stages():
    tasks = [task("start", "08:00", "08:00"), task("fast", "08:00", "09:00"),
             task("slow", "08:00", "10:00"), task("join", "10:00", "10:00"),
             task("finish", "10:00", "10:00")]
    previous = {"start": [], "fast": ["start"], "slow": ["start"],
                "join": ["fast", "slow"], "finish": ["join"]}
    chain = critical_chain(tasks, previous)
    assert chain["ids"] == ["start", "slow", "join", "finish"]
    assert [edge["edge_type"] for edge in chain["edges"]] == ["process"] * 3


@pytest.mark.parametrize("resource,edge_type", [("machine_ref", "machine"), ("operator_ref", "operator")])
def test_resource_can_control_start_after_the_process_predecessor_finishes(resource, edge_type):
    tasks = [task("process", "08:00", "09:00"), task("resource", "08:00", "10:00", **{resource: "R"}),
             task("target", "10:00", "11:00", **{resource: "R"})]
    chain = critical_chain(tasks, {"process": [], "resource": [], "target": ["process"]})
    assert chain["ids"] == ["resource", "target"]
    assert chain["edges"][0]["edge_type"] == edge_type


def test_equal_time_selection_uses_permanent_operation_identity_after_adoption():
    tasks = [task("candidate-a", "08:00", "09:00", operation_ref="operation-b"),
             task("candidate-z", "08:00", "09:00", operation_ref="operation-a"),
             task("candidate-end", "09:00", "10:00", operation_ref="operation-end")]
    previous = {"candidate-a": [], "candidate-z": [], "candidate-end": ["candidate-a", "candidate-z"]}
    before = critical_chain(tasks, previous)
    renamed = {"candidate-a": "adopted-z", "candidate-z": "adopted-a", "candidate-end": "adopted-end"}
    after = critical_chain(
        [(dict(item, task_ref=renamed[item["task_ref"]]), interval) for item, interval in reversed(tasks)],
        {renamed[child]: [renamed[parent] for parent in parents] for child, parents in previous.items()},
    )
    assert after["ids"] == [renamed[key] for key in before["ids"]]


def test_point_operation_does_not_interrupt_or_create_resource_occupancy():
    tasks = [task("occupied", "08:00", "10:00", machine_ref="M"),
             task("point", "09:00", "09:00", machine_ref="M"),
             task("next", "10:00", "11:00", machine_ref="M")]
    chain = critical_chain(tasks, {"occupied": [], "point": [], "next": []})
    assert chain["ids"] == ["occupied", "next"]
    assert chain["edges"][0]["edge_type"] == "machine"


def test_critical_chain_preserves_padded_identities_without_spurious_predecessors():
    tasks = [
        task("padded", "08:00", "10:00", machine_ref=" M1 ", operator_ref=" O1 "),
        task("clean", "10:00", "11:00", machine_ref="M1", operator_ref="O1"),
    ]
    chain = critical_chain(tasks, {"padded": [], "clean": []})
    assert chain["ids"] == ["clean"]
    assert chain["edges"] == []


def test_multi_segment_resource_edges_carry_zero_based_segment_indices_and_respect_causality():
    seed = task(
        "seed",
        "08:00",
        "12:00",
        segments=[("08:00", "10:00", "M1", "O1"), ("10:00", "12:00", "M2", "O2")],
    )
    m1_chain = critical_chain(
        [seed, task("after-m1", "10:00", "13:00", machine_ref="M1", operator_ref="O3")],
        {"seed": [], "after-m1": []},
    )
    assert m1_chain == {
        "ids": ["seed", "after-m1"],
        "edges": [{"from": "seed", "to": "after-m1", "edge_type": "machine", "from_segment": 0}],
    }

    m2_target = task(
        "after-m2",
        "11:00",
        "14:00",
        segments=[("11:00", "12:00", "M3", "O3"), ("12:00", "14:00", "M2", "O3")],
    )
    m2_chain = critical_chain([seed, m2_target], {"seed": [], "after-m2": []})
    assert m2_chain == {
        "ids": ["seed", "after-m2"],
        "edges": [{"from": "seed", "to": "after-m2", "edge_type": "machine", "from_segment": 1, "to_segment": 1}],
    }

    # Process edges connect whole operations and omit segment keys even when endpoints are multi-segment.
    proc_chain = critical_chain(
        [seed, task("proc-next", "12:00", "13:00", segments=[("12:00", "12:30", "M3", "O3"), ("12:30", "13:00", "M4", "O4")])],
        {"seed": [], "proc-next": ["seed"]},
    )
    assert proc_chain["edges"] == [{"from": "seed", "to": "proc-next", "edge_type": "process"}]

    # Shift-swap at 10:00 (X: M1->M2, Y: M2->M1) must never cycle through a later segment of the predecessor.
    swap_x = task("swap-x", "08:00", "12:00", segments=[("08:00", "10:00", "M1", "O1"), ("10:00", "12:00", "M2", "O2")])
    swap_y = task("swap-y", "08:00", "12:00", segments=[("08:00", "10:00", "M2", "O3"), ("10:00", "12:00", "M1", "O4")])
    swap_chain = critical_chain([swap_x, swap_y], {"swap-x": [], "swap-y": []})
    assert swap_chain["ids"] == ["swap-x", "swap-y"]
    assert swap_chain["edges"] == [{"from": "swap-x", "to": "swap-y", "edge_type": "machine", "from_segment": 0, "to_segment": 1}]


def test_parallel_resource_occupancy_links_following_task_to_latest_released_segment():
    # 同操作员并发实占：A（08:00-12:00）与短段 B（09:00-10:00）重叠，12:00 开始的 C 必须连向最晚释放的 A 而非 B。
    tasks = [
        task("long-a", "08:00", "12:00", machine_ref="M1", operator_ref="O1"),
        task("short-b", "09:00", "10:00", machine_ref="M2", operator_ref="O1"),
        task("next-c", "12:00", "13:00", machine_ref="M3", operator_ref="O1"),
    ]
    chain = critical_chain(tasks, {"long-a": [], "short-b": [], "next-c": []})
    assert chain == {
        "ids": ["long-a", "next-c"],
        "edges": [{"from": "long-a", "to": "next-c", "edge_type": "operator"}],
    }

    # 多段任务后段（12:00-13:00）遇到自身更晚释放前段（08:00-11:30）时，须退选不同节点的最晚释放段 B（09:00-11:00）。
    multi_a = task(
        "multi-a",
        "08:00",
        "13:00",
        segments=[("08:00", "11:30", "M1", "O1"), ("12:00", "13:00", "M2", "O1")],
    )
    peer_b = task("peer-b", "09:00", "11:00", machine_ref="M3", operator_ref="O1")
    peer_chain = critical_chain([multi_a, peer_b], {"multi-a": [], "peer-b": []})
    assert peer_chain == {
        "ids": ["peer-b", "multi-a"],
        "edges": [{"from": "peer-b", "to": "multi-a", "edge_type": "operator", "to_segment": 1}],
    }


def test_critical_chain_heap_monotonicity_matches_exhaustive_reference_across_100_cases():
    """OD 25：验证正时长资源段最小堆单调弹出 O(1) 维护与暴力全扫基准在 100 组随机并发/多段用例上 100% 一致。"""
    import random
    from datetime import timedelta

    from core.services.scheduler.gantt.critical_chain import _build_prev_by_resource

    base = datetime(2026, 10, 12, 8, 0, 0)

    def exhaustive_prev_by_resource(nodes, *, resource_index, edge_type):
        by_res = {}
        for node in nodes.values():
            for seg in node["segments"]:
                rid = seg[resource_index]
                if rid:
                    by_res.setdefault(rid, []).append((seg[0], seg[1], node["order"], node["id"], seg[4]))
        expected = {}
        for items in by_res.values():
            items.sort(key=lambda x: (x[0], x[1], x[2], x[3], -1 if x[4] is None else x[4]))
            for cur_start, _cur_end, _cur_order, cur_node_id, cur_seg_idx in items:
                candidates = [
                    (e, o, nid, -1 if s is None else s, s)
                    for _st, e, o, nid, s in items
                    if e <= cur_start and nid != cur_node_id
                ]
                if candidates:
                    fin_end, fin_order, fin_node_id, _, fin_seg_idx = max(candidates, key=lambda c: c[:4])
                    expected.setdefault(cur_node_id, []).append(
                        (fin_end, fin_order, fin_node_id, edge_type, fin_seg_idx, cur_seg_idx)
                    )
        return expected

    rng = random.Random(20261125)
    for case_idx in range(100):
        node_count = rng.randint(4, 12)
        nodes = {}
        for idx in range(node_count):
            seg_count = rng.randint(1, 3)
            multi = seg_count > 1
            segs = []
            cursor = rng.randint(0, 12) * 10
            for sidx in range(seg_count):
                if sidx > 0:
                    cursor += rng.choice([0, 10, 20, 30])
                dur = rng.randint(1, 6) * 10
                segs.append((
                    base + timedelta(minutes=cursor),
                    base + timedelta(minutes=cursor + dur),
                    rng.choice(["M1", "M2"]),
                    rng.choice(["O1", "O2"]),
                    sidx if multi else None,
                ))
                cursor += dur
            nid = f"n-{case_idx}-{idx}"
            nodes[nid] = {
                "id": nid,
                "order": idx,
                "start": segs[0][0],
                "end": segs[-1][1],
                "segments": tuple(segs),
            }
        for resource_index, edge_type in ((2, "machine"), (3, "operator")):
            actual = _build_prev_by_resource(nodes, resource_index=resource_index, edge_type=edge_type)
            expected = exhaustive_prev_by_resource(nodes, resource_index=resource_index, edge_type=edge_type)
            assert {k: sorted(v) for k, v in actual.items()} == {k: sorted(v) for k, v in expected.items()}
