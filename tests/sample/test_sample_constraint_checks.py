"""Small independent examples for the sample's preserved scheduling rules."""

import copy
from datetime import datetime

import pytest

from web.sample_suite.sample_constraint_checks import check_candidate, check_positive_interval_capacity


@pytest.fixture
def candidate_inputs():
    fields = {"quantity": 2, "priority": "urgent", "due_date": "2026-09-05", "ready_date": "2026-09-01"}
    operations = [
        {"seq": 1, "source": "internal", "op_type_code": "TURN", "supplier_code": None},
        {"seq": 2, "source": "external", "op_type_code": "HEAT", "supplier_code": "S"},
        {"seq": 3, "source": "external", "op_type_code": "COAT", "supplier_code": "S"},
    ]
    part = {"business_code": "P", "operations": operations, "groups": [{"sequences": [2, 3]}]}
    blueprint = {
        "parts": [part],
        "batches": [{"business_code": "B", "part_code": "P", "fields": fields}],
        "resources": {
            "machines": [{"business_code": "M", "relationships": {"op_type_codes": ["TURN"]}}],
            "operators": [
                {
                    "business_code": "O",
                    "fields": {"max_concurrent_machines": 1},
                    "relationships": {"skill_codes": ["TURN"]},
                }
            ],
        },
        "operator_machine_permissions": [{"operator_code": "O", "machine_codes": ["M"]}],
        "schedule_window": {"start_date": "2026-09-01", "end_date": "2026-09-05"},
        "calendar_days": [],
        "operator_calendar_days": [],
        "machine_downtimes": [],
    }
    seed = {
        "blueprint": blueprint,
        "operation_refs": {"B": {"1": "OP1", "2": "OP2", "3": "OP3"}},
        "refs": {
            "batch": {"B": "batch-ref"},
            "machine": {"M": "machine-ref"},
            "operator": {"O": "operator-ref"},
            "supplier": {"S": "supplier-ref"},
        },
    }
    tasks = [
        {
            "operation_ref": "OP1",
            "batch_ref": "batch-ref",
            "sequence": 1,
            "quantity": 2,
            "source": "internal",
            "due_date": "2026-09-05",
            "start": "2026-09-01T08:00:00",
            "end": "2026-09-01T09:00:00",
            "machine": {"ref": "machine-ref"},
            "operator": {"ref": "operator-ref"},
            "supplier": None,
        }
    ]
    for sequence in (2, 3):
        tasks.append(
            {
                "operation_ref": "OP" + str(sequence),
                "batch_ref": "batch-ref",
                "sequence": sequence,
                "quantity": 2,
                "source": "external",
                "due_date": "2026-09-05",
                "start": "2026-09-01T09:00:00",
                "end": "2026-09-02T09:00:00",
                "machine": None,
                "operator": None,
                "supplier": {"ref": "supplier-ref"},
            }
        )
    workspace = {
        "tasks_complete": True,
        "tasks": tasks,
        "unplanned_operation_count": 0,
        "candidate": {"completeness": "complete"},
    }
    preflight = {
        "tasks": [
            {"operation_ref": "OP1", "material_ready_date": "2026-09-01"},
            {"operation_ref": "OP2", "material_ready_date": None},
            {"operation_ref": "OP3", "material_ready_date": None},
        ]
    }
    return workspace, seed, preflight


def test_preserved_counts_and_merged_external_period(candidate_inputs):
    result = check_candidate(*candidate_inputs)
    assert result["operation_count"] == 3 and result["batch_count"] == 1
    assert result["source_counts"] == {"internal": 1, "external": 2}
    assert (
        result["qualified_internal_tasks"] == result["merged_external_cycles"] == result["material_release_checks"] == 1
    )
    assert result["precedence_checks"] == 2 and result["peak_operator_concurrency"] == 1
    assert result["machine_count"] == result["operator_count"] == 1
    assert result["priority_counts"] == {"urgent": 1}


@pytest.mark.parametrize(
    "index, field, value, message",
    [
        (0, "quantity", 3, "数量"),
        (0, "source", "external", "归属"),
        (0, "due_date", "2026-09-06", "交期"),
        (0, "start", "2026-08-31T08:00:00", "窗口"),
        (1, "start", "2026-09-01T08:30:00", "后道"),
        (2, "end", "2026-09-02T10:00:00", "同一真实周期"),
        (0, "machine", None, "真实设备"),
        (1, "operator", {"ref": "operator-ref"}, "占用了内部"),
        (1, "supplier", {"ref": "other-supplier"}, "供应商"),
    ],
)
def test_each_existing_task_rule_still_rejects(candidate_inputs, index, field, value, message):
    workspace, seed, preflight = candidate_inputs
    workspace["tasks"][index][field] = value
    with pytest.raises(RuntimeError, match=message):
        check_candidate(workspace, seed, preflight)


@pytest.mark.parametrize(
    "kind, relation, message", [("machines", "op_type_codes", "设备工种"), ("operators", "skill_codes", "人员技能")]
)
def test_qualification_rules_are_not_weakened(candidate_inputs, kind, relation, message):
    workspace, seed, preflight = candidate_inputs
    seed["blueprint"]["resources"][kind][0]["relationships"][relation] = []
    with pytest.raises(RuntimeError, match=message):
        check_candidate(workspace, seed, preflight)


def test_permission_and_release_rules_are_not_weakened(candidate_inputs):
    workspace, seed, preflight = candidate_inputs
    original_permissions = seed["blueprint"]["operator_machine_permissions"]
    seed["blueprint"]["operator_machine_permissions"] = []
    with pytest.raises(RuntimeError, match="操作关系"):
        check_candidate(workspace, seed, preflight)
    seed["blueprint"]["operator_machine_permissions"] = original_permissions

    original_material_ready_date = preflight["tasks"][0]["material_ready_date"]
    preflight["tasks"][0]["material_ready_date"] = "2026-09-02"
    with pytest.raises(RuntimeError, match="物料放行"):
        check_candidate(workspace, seed, preflight)
    preflight["tasks"][0]["material_ready_date"] = original_material_ready_date

    original_ready_date = seed["blueprint"]["batches"][0]["fields"]["ready_date"]
    seed["blueprint"]["batches"][0]["fields"]["ready_date"] = "2026-09-02"
    with pytest.raises(RuntimeError, match="批次齐套日期"):
        check_candidate(workspace, seed, preflight)
    seed["blueprint"]["batches"][0]["fields"]["ready_date"] = original_ready_date


def test_shared_resource_overlap_is_still_rejected(candidate_inputs):
    workspace, seed, preflight = candidate_inputs
    other = copy.deepcopy(seed["blueprint"]["batches"][0])
    other["business_code"] = "B2"
    seed["blueprint"]["batches"].append(other)
    seed["refs"]["batch"]["B2"] = "batch-two"
    seed["operation_refs"]["B2"] = {"1": "OTHER1", "2": "OTHER2", "3": "OTHER3"}
    for task in copy.deepcopy(workspace["tasks"]):
        task.update(operation_ref="OTHER" + str(task["sequence"]), batch_ref="batch-two")
        if task["source"] == "internal":
            task.update(start="2026-09-01T08:30:00", end="2026-09-01T09:30:00")
        else:
            task.update(start="2026-09-01T09:30:00", end="2026-09-02T09:30:00")
        workspace["tasks"].append(task)
        preflight["tasks"].append({"operation_ref": task["operation_ref"], "material_ready_date": None})
    with pytest.raises(RuntimeError, match="资源.*并发占用超出容量"):
        check_candidate(workspace, seed, preflight)


def test_operator_multi_machine_capacity_allows_up_to_limit_and_rejects_above(candidate_inputs):
    workspace, seed, preflight = candidate_inputs
    blueprint = seed["blueprint"]
    blueprint["resources"]["operators"][0]["business_code"] = "O1"
    blueprint["resources"]["operators"][0]["fields"]["max_concurrent_machines"] = 2
    seed["refs"]["operator"] = {"O1": "operator-ref"}
    blueprint["resources"]["machines"].extend(
        {"business_code": code, "relationships": {"op_type_codes": ["TURN"]}} for code in ("M2", "M3")
    )
    seed["refs"]["machine"].update({"M2": "machine-ref-2", "M3": "machine-ref-3"})
    blueprint["operator_machine_permissions"] = [{"operator_code": "O1", "machine_codes": ["M", "M2", "M3"]}]

    def add_parallel_batch(code, batch_ref, op_prefix, machine_ref):
        other = copy.deepcopy(blueprint["batches"][0])
        other["business_code"] = code
        blueprint["batches"].append(other)
        seed["refs"]["batch"][code] = batch_ref
        seed["operation_refs"][code] = {str(seq): f"{op_prefix}{seq}" for seq in (1, 2, 3)}
        for task in copy.deepcopy(workspace["tasks"][:3]):
            task.update(operation_ref=f"{op_prefix}{task['sequence']}", batch_ref=batch_ref)
            if task["source"] == "internal":
                task["machine"] = {"ref": machine_ref}
            workspace["tasks"].append(task)
            preflight["tasks"].append({"operation_ref": task["operation_ref"], "material_ready_date": None})

    # K=2 人员 O1 同时在 M、M2 两台设备并行（08:00-09:00）合法通过。
    add_parallel_batch("B2", "batch-two", "B2OP", "machine-ref-2")
    result = check_candidate(workspace, seed, preflight)
    assert result["operation_count"] == 6
    assert result["machine_count"] == 2
    assert result["operator_count"] == 1
    assert result["peak_operator_concurrency"] == 2

    # 同刻叠加第 3 台设备 M3 超过上限 2，必须报人员容量超限。
    add_parallel_batch("B3", "batch-three", "B3OP", "machine-ref-3")
    with pytest.raises(RuntimeError, match="operator资源operator-ref.*并发占用超出容量 2（并发 3）"):
        check_candidate(workspace, seed, preflight)


def test_machine_exclusive_under_k2_and_peak_operator_max_across_operators(candidate_inputs):
    workspace, seed, preflight = candidate_inputs
    blueprint = seed["blueprint"]
    blueprint["resources"]["operators"] = [
        {"business_code": "O1", "fields": {"max_concurrent_machines": 2}, "relationships": {"skill_codes": ["TURN"]}},
        {"business_code": "O2", "fields": {"max_concurrent_machines": 2}, "relationships": {"skill_codes": ["TURN"]}},
    ]
    seed["refs"]["operator"] = {"O1": "operator-ref-1", "O2": "operator-ref-2"}
    workspace["tasks"][0]["operator"] = {"ref": "operator-ref-1"}
    blueprint["resources"]["machines"].extend(
        {"business_code": code, "relationships": {"op_type_codes": ["TURN"]}} for code in ("M2", "M3")
    )
    seed["refs"]["machine"].update({"M2": "machine-ref-2", "M3": "machine-ref-3"})
    blueprint["operator_machine_permissions"] = [
        {"operator_code": "O1", "machine_codes": ["M", "M2"]},
        {"operator_code": "O2", "machine_codes": ["M3"]},
    ]

    def add_batch(code, batch_ref, op_prefix, machine_ref, operator_ref):
        other = copy.deepcopy(blueprint["batches"][0])
        other["business_code"] = code
        other["fields"]["ready_date"] = None
        blueprint["batches"].append(other)
        seed["refs"]["batch"][code] = batch_ref
        seed["operation_refs"][code] = {str(seq): f"{op_prefix}{seq}" for seq in (1, 2, 3)}
        for task in copy.deepcopy(workspace["tasks"][:3]):
            task.update(operation_ref=f"{op_prefix}{task['sequence']}", batch_ref=batch_ref)
            if task["source"] == "internal":
                task["machine"] = {"ref": machine_ref}
                task["operator"] = {"ref": operator_ref}
            workspace["tasks"].append(task)
            preflight["tasks"].append({"operation_ref": task["operation_ref"], "material_ready_date": None})

    # O1（K=2）双机并行峰值 2，紧接按遍历顺序在后的 O2（K=2）单机运行峰值 1，总峰值必须保留 max == 2。
    add_batch("B2", "batch-two", "B2OP", "machine-ref-2", "operator-ref-1")
    add_batch("B3", "batch-three", "B3OP", "machine-ref-3", "operator-ref-2")
    result = check_candidate(workspace, seed, preflight)
    assert result["operator_count"] == 2
    assert result["peak_operator_concurrency"] == 2

    # 人员 O1 虽然 K=2，但两批同时排在同一台设备 M 上必须报 machine资源 超容拒绝。
    b2_internal = next(task for task in workspace["tasks"] if task["operation_ref"] == "B2OP1")
    b2_internal["machine"] = {"ref": "machine-ref"}
    with pytest.raises(RuntimeError, match="machine资源machine-ref.*并发占用超出容量 1（并发 2）"):
        check_candidate(workspace, seed, preflight)


def test_capacity_check_exempts_pure_history_and_rejects_mixed_overflow():
    t0, t1, t2, t3 = (
        datetime(2026, 9, 1, 8, 0),
        datetime(2026, 9, 1, 9, 0),
        datetime(2026, 9, 1, 10, 0),
        datetime(2026, 9, 1, 11, 0),
    )
    # K=2 下 3 道纯历史重叠（is_planned=False）豁免通过，且计划并发峰值为 0。
    pure_history = [(t0, t2, "H1", False), (t0, t2, "H2", False), (t1, t2, "H3", False)]
    assert check_positive_interval_capacity(pure_history, 2, resource_label="人员O1") == 0

    # K=2 下 1 历史 + 1 计划合法通过（峰值 1）；2 历史 + 1 计划超容拒绝。
    allowed_mixed = [(t0, t2, "H1", False), (t0, t2, "P1", True)]
    assert check_positive_interval_capacity(allowed_mixed, 2, resource_label="人员O1") == 1

    overflow_mixed = [(t0, t2, "H1", False), (t0, t2, "H2", False), (t1, t2, "P1", True)]
    with pytest.raises(RuntimeError, match="人员O1.*并发占用超出容量 2（并发 3）"):
        check_positive_interval_capacity(overflow_mixed, 2, resource_label="人员O1")

    # K=2 下两道计划 [08:00, 11:00) 先开始、一道历史 [09:00, 10:00) 后开始，必须拒绝。
    planned_then_history = [(t0, t3, "P1", True), (t0, t3, "P2", True), (t1, t2, "H1", False)]
    with pytest.raises(RuntimeError, match="人员O1.*并发占用超出容量 2（并发 3）"):
        check_positive_interval_capacity(planned_then_history, 2, resource_label="人员O1")


def test_capacity_check_deduplicates_same_op_and_enforces_zero_capacity():
    t0, t1, t2, t3 = (
        datetime(2026, 9, 1, 8, 0),
        datetime(2026, 9, 1, 9, 0),
        datetime(2026, 9, 1, 10, 0),
        datetime(2026, 9, 1, 11, 0),
    )
    # 同工序多段（纯计划或历史+计划）按身份去重，K=1 下不误判超容。
    multi_seg_planned = [(t0, t2, 101, True), (t1, t3, 101, True)]
    assert check_positive_interval_capacity(multi_seg_planned, 1, resource_label="人员O1") == 1

    same_op_mixed = [(t0, t2, "OP1", False), (t1, t3, "OP1", True)]
    assert check_positive_interval_capacity(same_op_mixed, 1, resource_label="人员O1") == 1

    # K=0（离职/缺失人员）：仅历史通过，一旦叠加计划段立即拒绝；同时验证 int/str 身份混排不抛 TypeError。
    assert (
        check_positive_interval_capacity(
            [(t0, t2, 101, False), (t0, t2, "downtime:0", False)], 0, resource_label="人员O0"
        )
        == 0
    )
    with pytest.raises(RuntimeError, match="人员O0.*并发占用超出容量 0（并发 2）"):
        check_positive_interval_capacity([(t0, t2, 101, False), (t0, t2, "P1", True)], 0, resource_label="人员O0")

    # 半开区间 [t0, t1) 接边 [t1, t2) 同刻先结束再开始，K=1 下不误判超容且峰值为 1。
    assert (
        check_positive_interval_capacity([(t0, t1, "P1", True), (t1, t2, "P2", True)], 1, resource_label="设备M1") == 1
    )
