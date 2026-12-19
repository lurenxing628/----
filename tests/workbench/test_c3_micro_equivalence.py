"""C1 preflight projection decoupling and C3 five micro-optimization equivalence regressions."""

import json
import math
import sqlite3
from dataclasses import asdict
from datetime import datetime

import pytest

from core.models.enums import (
    MergeMode,
    OperationEffortBasis,
    OperationQuantityBasis,
    OperationRequirementRole,
    OperationSetupState,
    RetentionReason,
    SourceType,
)
from core.models.workbench_run_effort import RUNTIME_EFFORT_ITEM_KEYS, OperationEffort
from core.services.workbench.facts import decision_read_model as drm
from core.services.workbench.facts.arrangement_segments import (
    ArrangementSegment,
    HistorySegment,
    arrangement_segments,
)
from core.services.workbench.facts.decision_read_models import ARRANGEMENT_COLUMNS
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.run import preflight_result
from core.services.workbench.run.preflight import PreflightService, evaluate_preflight
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import encode_decision_read_models
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.terminal_tx_observer import observe_transactions
from web.routes.workbench.preflight import (
    admit_preflight_input_token,
    evaluate_preflight_input,
    issue_preflight_input_token,
    load_preflight_input,
)


def _reference_arrangement_segments(*, source, retention_reason, interval, machine, operator, history):
    if source != SourceType.INTERNAL.value:
        return ()
    start, end = interval
    if retention_reason == RetentionReason.REPORT_PROTECTED.value:
        ordered = sorted(history, key=lambda seg: (seg.start, seg.end))
        return tuple(
            ArrangementSegment(
                role="actual",
                index=idx,
                start=seg.start,
                end=seg.end,
                machine=seg.machine,
                operator=seg.operator,
                report_ref=seg.report_ref,
            )
            for idx, seg in enumerate(ordered)
        )
    entries = [(seg.start, seg.end, 0, "actual", seg.machine, seg.operator, seg.report_ref) for seg in history]
    if start < end:
        entries.append((start, end, 1, "planned", machine, operator, None))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(
        ArrangementSegment(
            role=role,
            index=idx,
            start=seg_start,
            end=seg_end,
            machine=seg_machine,
            operator=seg_operator,
            report_ref=report_ref,
        )
        for idx, (seg_start, seg_end, _, role, seg_machine, seg_operator, report_ref) in enumerate(entries)
    )


def _reference_arrangements(tasks, actual_occupancies, columns):
    rows, resources, positions = [], [], {}

    def intern(kind, resource):
        if resource is None:
            return None
        key = kind, resource["ref"], resource["label"]
        if key not in positions:
            positions[key] = len(resources)
            resources.append({"kind": kind, "ref": key[1], "label": key[2]})
        return positions[key]

    for task in tasks:
        res_idx = {
            f"{kind}_resource_index": intern(kind, task[kind])
            for kind in ("machine", "operator", "supplier")
        }
        rows.append(
            [
                res_idx[field]
                if field in res_idx
                else task.get(field)
                if field in ("event_kind", "occupies_resources")
                else task[field]
                for field in columns
            ]
        )
    encoded_actual = {
        row_ref: [
            [
                seg_start.isoformat(),
                seg_end.isoformat(),
                intern("machine", machine),
                intern("operator", operator),
            ]
            for seg_start, seg_end, machine, operator in segs
        ]
        for row_ref, segs in actual_occupancies.items()
    }
    return {
        "columns": list(columns),
        "rows": rows,
        "resource_values": resources,
        "actual_occupancies": encoded_actual,
    }


def test_c3_operation_effort_to_dict_matches_asdict_and_isolates_gaps():
    efforts = [
        OperationEffort(
            op_id=101,
            batch_id="B1",
            piece_id=None,
            source=SourceType.INTERNAL.value,
            target_quantity=10,
            remaining_quantity=7,
            execution_target_quantity=12,
            execution_quantity_basis=OperationQuantityBasis.BATCH.value,
            setup_standard_us=1_800_000_000,
            processing_standard_us=7_200_000_000,
            required_standard_us=9_000_000_000,
            setup_state=OperationSetupState.PENDING.value,
            requirement_role=OperationRequirementRole.NEW_SCHEDULE.value,
            quantity_basis=OperationQuantityBasis.BATCH.value,
        ),
        OperationEffort(
            op_id=202,
            batch_id="B2",
            piece_id="P-1",
            source=SourceType.EXTERNAL.value,
            target_quantity=5,
            remaining_quantity=3,
            execution_target_quantity=8,
            execution_quantity_basis=OperationQuantityBasis.PIECE.value,
            setup_standard_us=0,
            processing_standard_us=None,
            required_standard_us=None,
            setup_state=OperationSetupState.EXTERNAL.value,
            requirement_role=OperationRequirementRole.RETAINED.value,
            quantity_basis=OperationQuantityBasis.PIECE.value,
            external_cycle_us=86_400_000_000,
            external_group_id="EG-1",
            external_merge_mode=MergeMode.MERGED.value,
            data_gaps=({"code": "hours_missing", "field": "processing_standard_us", "message": "缺单件工时"},),
            slot_quantity=4,
        ),
    ]
    saved_items = []
    identities = {}
    op_refs = []
    for effort in efforts:
        got = effort.to_dict()
        expected = asdict(effort)
        expected["data_gaps"] = list(expected["data_gaps"])
        assert got == expected
        assert frozenset(got) == RUNTIME_EFFORT_ITEM_KEYS - {"operation_ref"}
        assert isinstance(got["data_gaps"], list)
        op_ref = new_ref()
        op_refs.append(op_ref)
        saved_items.append({**got, "operation_ref": op_ref})
        identities[op_ref] = effort.op_id

    admitted = saved_operation_efforts(
        {"effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value, "items": saved_items},
        identities=identities,
    )
    assert set(admitted) == set(identities)
    assert admitted[op_refs[0]]["target_quantity"] != admitted[op_refs[0]]["execution_target_quantity"]
    assert admitted[op_refs[1]]["target_quantity"] != admitted[op_refs[1]]["execution_target_quantity"]

    populated = efforts[1]
    exported = populated.to_dict()
    exported["data_gaps"][0]["field"] = "mutated"
    assert populated.data_gaps[0]["field"] == "processing_standard_us"


def test_c3_canonical_json_byte_equivalence_and_tx_observer_compatibility():
    samples = [
        {"b": 1, "a": "中文/测试", "nested": [True, False, None, 0, -1, 3.25]},
        [],
        {},
        {"k": [{"z": 1, "a": 2}, {"中文键": "值"}]},
    ]
    for sample in samples:
        expected = json.dumps(sample, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        assert canonical_json(sample) == expected

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            canonical_json({"x": bad})

    conn = sqlite3.connect(":memory:")
    try:
        with observe_transactions(conn) as log:
            text = canonical_json({"ok": True, "label": "观察探针"})
        assert text == '{"label":"观察探针","ok":true}'
        assert "JSONEncoder.encode" in log.json_calls_outside_write_transactions()
    finally:
        conn.close()


def test_c3_encode_decision_read_models_matches_reference_packet():
    read_models = {
        "run_model": {
            "header": {"state": "complete"},
            "context": {"range_start": "2026-09-09T00:00:00"},
            "memberships": {"operation_refs": ["op-1"]},
            "official": {"identity": {"state": "available"}},
            "process": {"steps": []},
            "actual_background": [],
        },
        "candidate_models": [
            {
                "candidate_ref": "cand-1",
                "summary": {"rank": 1},
                "preparation": {"items": []},
                "completion": {"done": 1},
                "arrangements": {"rows": []},
                "occupancy": {"rows": []},
            }
        ],
        "side_batches": [
            {
                "side_key": "official",
                "batch_ref": "batch-1",
                "batch_label": "B1",
                "status": "incomplete",
                "deferred_count": 2,
                "unplanned_count": 5,
                "detail": {"delivery": {"batch_ref": "batch-1"}, "task_bounds_us": [10, 20]},
            }
        ],
        "operation_catalog": [
            {
                "operation_ref": "op-1",
                "batch_ref": "batch-1",
                "batch_label": "B1",
                "sequence": 1,
                "saved_machine_ref": "m-1",
                "label": {"operation_ref": "op-1", "process_label": "车削"},
            }
        ],
        "side_operations": [
            {
                "side_key": "cand-1",
                "operation_ref": "op-1",
                "arranged": 1,
                "deferred": 0,
                "allocation_state": "new_schedule",
                "is_remaining": 0,
                "start_us": 100,
                "end_us": 200,
                "machine_identity": "m:m-1",
                "operator_identity": "o:o-1",
                "supplier_identity": "",
                "source": "internal",
                "resource_refs": ["m-1", "o-1"],
                "setup_us": 10,
                "required_us": 90,
                "arrangement": {"segment": {"row_ref": "r-1"}, "bounds_us": [100, 200]},
                "preparation": {"allocation_state": "new_schedule"},
            },
            {
                "side_key": "official",
                "operation_ref": "op-2",
                "arranged": 0,
                "deferred": 1,
                "allocation_state": "deferred",
                "is_remaining": 1,
                "start_us": None,
                "end_us": None,
                "machine_identity": None,
                "operator_identity": None,
                "supplier_identity": None,
                "source": None,
                "resource_refs": [],
                "setup_us": None,
                "required_us": None,
                "arrangement": None,
                "preparation": {"allocation_state": "deferred"},
            },
        ],
        "catalog_machines": [{"machine_ref": "m-1", "label": "车床1"}],
    }
    got = encode_decision_read_models(read_models)
    expected_side_batches = [
        {**{k: v for k, v in row.items() if k != "detail"}, "detail_json": canonical_json(row["detail"])}
        for row in read_models["side_batches"]
    ]
    expected_catalog = [
        {**{k: v for k, v in row.items() if k != "label"}, "label_json": canonical_json(row["label"])}
        for row in read_models["operation_catalog"]
    ]
    expected_side_ops = [
        {
            **{k: v for k, v in row.items() if k not in ("resource_refs", "arrangement", "preparation")},
            "resource_refs_json": canonical_json(row["resource_refs"]),
            "arrangement_json": None if row["arrangement"] is None else canonical_json(row["arrangement"]),
            "preparation_json": canonical_json(row["preparation"]),
        }
        for row in read_models["side_operations"]
    ]
    assert got["side_batches"] == expected_side_batches
    assert got["operation_catalog"] == expected_catalog
    assert got["side_operations"] == expected_side_ops
    assert got["side_operations"][1]["arrangement_json"] is None


def test_c3_arrangement_segments_fast_path_matches_reference():
    t0 = datetime(2026, 9, 9, 8, 0)
    t1 = datetime(2026, 9, 9, 10, 0)
    t2 = datetime(2026, 9, 9, 12, 0)
    m1, o1 = {"ref": "m-1", "label": "M1"}, {"ref": "o-1", "label": "O1"}
    m2, o2 = {"ref": "m-2", "label": "M2"}, {"ref": "o-2", "label": "O2"}
    hist = (
        HistorySegment(start=t1, end=t2, machine=m2, operator=o2, report_ref="rep-2"),
        HistorySegment(start=t0, end=t1, machine=m1, operator=o1, report_ref="rep-1"),
    )
    cases = [
        dict(source=SourceType.EXTERNAL.value, retention_reason=None, interval=(t0, t1), machine=None, operator=None, history=()),
        dict(source=SourceType.INTERNAL.value, retention_reason=None, interval=(t0, t1), machine=m1, operator=o1, history=()),
        dict(source=SourceType.INTERNAL.value, retention_reason=None, interval=(t0, t0), machine=m1, operator=o1, history=()),
        dict(source=SourceType.INTERNAL.value, retention_reason=RetentionReason.REPORT_PROTECTED.value, interval=(t0, t2), machine=m1, operator=o1, history=hist),
        dict(source=SourceType.INTERNAL.value, retention_reason=RetentionReason.REPORT_PROTECTED.value, interval=(t0, t0), machine=m1, operator=o1, history=()),
        dict(source=SourceType.INTERNAL.value, retention_reason=None, interval=(t0, t1), machine=m2, operator=o2, history=hist),
    ]
    for kwargs in cases:
        assert arrangement_segments(**kwargs) == _reference_arrangement_segments(**kwargs)


def test_c3_arrangements_precomputed_plan_and_column_reordering(monkeypatch):
    tasks = [
        {
            "row_ref": "r-1",
            "operation_ref": "op-1",
            "batch_ref": "b-1",
            "batch_label": "B1",
            "process_label": "车削",
            "process_type_ref": "pt-1",
            "process_type_label": "车",
            "start": "2026-09-09T08:00:00",
            "end": "2026-09-09T10:00:00",
            "machine": {"ref": "m-1", "label": "车床1"},
            "operator": {"ref": "o-1", "label": "张三"},
            "supplier": None,
            "source": "internal",
            "retention_reason": None,
            "data_gaps": [],
        },
        {
            "row_ref": "r-2",
            "operation_ref": "op-2",
            "batch_ref": "b-1",
            "batch_label": "B1",
            "process_label": "自制零工时点事件",
            "process_type_ref": "pt-1",
            "process_type_label": "车",
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-09T10:00:00",
            "machine": {"ref": "m-2", "label": "车床2"},
            "operator": {"ref": "o-1", "label": "张三(改名)"},
            "supplier": None,
            "source": "internal",
            "retention_reason": "report_protected",
            "event_kind": "point",
            "occupies_resources": False,
            "data_gaps": [{"code": "x"}],
        },
        {
            "row_ref": "r-3",
            "operation_ref": "op-3",
            "batch_ref": "b-1",
            "batch_label": "B1",
            "process_label": "外协",
            "process_type_ref": "pt-2",
            "process_type_label": "热处理",
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-10T10:00:00",
            "machine": None,
            "operator": None,
            "supplier": {"ref": "s-1", "label": "供应商A"},
            "source": "external",
            "retention_reason": None,
            "data_gaps": [],
        },
    ]
    actual_occ = {
        "r-1": (
            (
                datetime(2026, 9, 9, 8, 0),
                datetime(2026, 9, 9, 9, 0),
                {"ref": "m-1", "label": "车床1"},
                {"ref": "o-2", "label": "李四"},
            ),
        )
    }
    assert drm._arrangements(tasks, actual_occ) == _reference_arrangements(tasks, actual_occ, ARRANGEMENT_COLUMNS)

    reordered = tuple(reversed(ARRANGEMENT_COLUMNS))
    monkeypatch.setattr(drm, "ARRANGEMENT_COLUMNS", reordered)
    monkeypatch.setattr(drm, "_ARRANGEMENT_ROW_PLAN", drm._arrangement_row_plan(reordered))
    assert drm._arrangements(tasks, actual_occ) == _reference_arrangements(tasks, actual_occ, reordered)


def test_c1_preflight_continuation_skips_public_projection_and_keeps_verdict(candidate_case, monkeypatch):
    case = candidate_case
    now = datetime(2026, 9, 9, 10, 0)
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")

    calls = {"public_row": 0, "counts": 0}
    orig_public_row = preflight_result._public_task_row
    orig_counts = preflight_result.result_counts

    def counting_public_row(*args, **kwargs):
        calls["public_row"] += 1
        return orig_public_row(*args, **kwargs)

    def counting_counts(*args, **kwargs):
        calls["counts"] += 1
        return orig_counts(*args, **kwargs)

    monkeypatch.setattr(preflight_result, "_public_task_row", counting_public_row)
    monkeypatch.setattr(preflight_result, "result_counts", counting_counts)

    # 1. evaluate_input 只产出共享结论，未调用 project_preflight_public_data 前不构造页面明细，且无 .data 兼容壳。
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now)
    assert not hasattr(prepared, "data")
    assert calls == {"public_row": 0, "counts": 0}
    assert prepared.blockers == ()
    assert prepared.calendar_check == "not_evaluated"

    # 2. 续用路径（loaded.continued == True）全程零构造页面明细。
    input_ref, _ = issue_preflight_input_token(prepared)
    admitted = admit_preflight_input_token(input_ref)
    with LivePreflightFacts.open(case.conn) as facts:
        loaded = load_preflight_input(case.conn, admitted, facts=facts)
    assert loaded.continued is True
    continued = evaluate_preflight_input(loaded, admitted, material_day="2026-09-09", evaluated_at=now)
    assert continued.blockers == prepared.blockers
    assert continued.warnings == prepared.warnings
    assert continued.calendar_check == prepared.calendar_check
    assert continued.chassis_batch_refs == prepared.chassis_batch_refs
    assert calls == {"public_row": 0, "counts": 0}

    # 正对照：显式调唯一公开投影出口 project_preflight_public_data 才会构造页面明细。
    public_data = project_preflight_public_data(prepared)
    assert calls["counts"] == 1 and calls["public_row"] == len(prepared.evaluation_rows) > 0
    assert public_data["blockers"] == list(prepared.blockers)
    assert public_data["warnings"] == list(prepared.warnings)
    assert public_data["calendar_check"] == prepared.calendar_check
    assert public_data["selected_batch_refs"] == list(prepared.selected_batch_refs)
    assert public_data["chassis_batch_refs"] == list(prepared.chassis_batch_refs)
    assert public_data["run_options"] == prepared.run_options

    # 3. 共享结论内完成无排产工序阻断判定（全跳过且无活跃受保护工序 -> no_eligible_tasks）。
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL WHERE id=?", (case.op_id,))
    case.conn.commit()
    skip_settings = {**settings, "missing_resource_policy": "exclude"}
    skipped_prepared = PreflightService(case.conn).evaluate_input(
        skip_settings, material_day="2026-09-09", evaluated_at=now
    )
    assert [b["code"] for b in skipped_prepared.blockers] == ["no_eligible_tasks"]
    with LivePreflightFacts.open(case.conn) as facts:
        loaded_skip = PreflightService(case.conn).load(
            skipped_prepared.run_input,
            facts=facts,
            expected_scope=(skipped_prepared.baseline_version, skipped_prepared.chassis_batch_refs),
        )
    continued_skip = evaluate_preflight(loaded_skip, material_day="2026-09-09", evaluated_at=now)
    assert [b["code"] for b in continued_skip.blockers] == ["no_eligible_tasks"]
