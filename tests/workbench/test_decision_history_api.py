"""Archived result identity, semantic comparisons and native complete history files."""

import csv
import io
import re
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import load_workbook

from core.services.workbench.history import projection as history_projection_mod
from core.services.workbench.history import reading as history_reading_mod
from core.shared.local_datetime import LocalWindow
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.decision_history_support import (
    BASE,
    api,
    clone_run,
    compare_conditions,
    copy_case,
    exported_history_references,
    four_source_case,
    read,
)
from tests.workbench.plan_catalog_support import update_schedule_rows
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute_two_objectives, retained
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.trial_support import whole_column_reads


@pytest.fixture(scope="module")
def history_template(tmp_path_factory):
    with four_source_case(tmp_path_factory.mktemp("decision-history-template")) as case:
        yield case


@pytest.fixture
def history_case(history_template, tmp_path):
    case: Any = copy_case(history_template, tmp_path)
    with case.app.app_context():
        yield case
    case.conn.close()


def test_history_event_keeps_all_metrics_but_enriches_only_its_candidate(candidate_case, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.preparation_projection import PREPARATION_METRICS, public_preparation_metric
    from core.services.workbench.history.metric_gate import COVERAGE_FIELDS
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.run.decision import decision_overview, materialize_overview
    from core.services.workbench.run.decision_resource_engine import DecisionResources
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query

    case = candidate_case
    run_ref, candidates = compute_two_objectives(case)
    candidate_ref = candidates[-1]
    start, end = "2026-09-09T00:00:00", "2026-09-10T00:00:00"
    with TransactionManager(case.conn).transaction():
        source = DecisionSource(
            CandidateStore(case.conn),
            run_ref,
            admitted_query=admit_decision_query(
                selected_candidate_ref=candidate_ref,
                range_start=start,
                range_end=end,
                resource_view="full_candidate",
            ),
        )
        materialize_overview(source)
    expected = decision_overview(source)
    selected = next(row for row in expected["candidates"] if row["candidate_ref"] == candidate_ref)
    calls, original = [], DecisionResources.metrics

    def metrics(engine, key, *, keys):
        calls.append(key)
        return original(engine, key, keys=keys)

    monkeypatch.setattr(DecisionResources, "metrics", metrics)
    all_keys = [row["key"] for row in expected["metric_definitions"]]
    hist_query, bounds = admit_history_query(
        {"metric_keys": all_keys, "range_start": start, "range_end": end},
        strict_json=True,
    )
    assert bounds is not None
    with TransactionManager(case.conn).transaction():
        reader = HistoryReader(case.conn, common_window=bounds)
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + run_ref]
        )
        descriptor = anchors["run:" + run_ref]
        materialize_history_metrics(reader, descriptor, hist_query)
    actual = reader.decision(run_ref, bounds, candidate_ref=candidate_ref, metric_keys=all_keys)
    assert "evaluations" not in actual["candidates"][0]
    assert actual["resource_cohort"] == expected["resource_cohort"]
    # 历史读到的是同一份内部指标（准备工时为整数微秒）；按总览的同一公开出口换算后与总览逐项相同。
    preparation_keys = {key for key, *_rest in PREPARATION_METRICS}
    actual_public = {
        key: public_preparation_metric(item) if key in preparation_keys
        else {field: val for field, val in item.items() if field not in COVERAGE_FIELDS}
        for key, item in actual["candidates"][0]["metrics"].items()
    }
    assert preparation_keys <= set(actual_public)
    assert all(type(actual["candidates"][0]["metrics"][key]["known_subtotal"]) is int for key in preparation_keys)
    assert actual_public == selected["metrics"]
    # 公开小时值直接对字面值：4 道工序加工标准工时共 12 小时、全部新安排，准备工时为 0。
    assert {key: (actual_public[key]["value"], actual_public[key]["known_subtotal"])
            for key in preparation_keys if actual_public[key]["value"]} == {
        "pending_processing_hours": (12.0, 12.0), "scheduled_processing_hours": (12.0, 12.0)}
    assert any(field in item for item in actual["candidates"][0]["metrics"].values() for field in COVERAGE_FIELDS)
    assert actual["candidates"][0]["coverage"]["schedulable"] == selected["coverage"]["schedulable"]
    assert actual["candidates"][0]["coverage"]["delivery"] == selected["coverage"]["delivery"]
    assert set(actual["candidates"][0]["coverage"]["resources"]) == {"machine", "operator"}
    assert calls == [candidate_ref]
    subset = reader.decision(run_ref, bounds, candidate_ref=candidate_ref, metric_keys=["makespan_hours"])
    assert "evaluations" not in subset["candidates"][0]
    assert set(subset["candidates"][0]["metrics"]) == {"makespan_hours"}
    projected = project_history_metrics(reader, descriptor, hist_query)
    assert {key: item["member_unit"] for key, item in projected["metrics"].items()} == {
        key: item["member_unit"] for key, item in selected["metrics"].items()
    }


def test_history_reads_one_run_over_several_windows_decoding_its_shared_facts_once(candidate_case, monkeypatch):
    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.transaction import TransactionManager
    from core.infrastructure.wire_codec import BIT_CHANGEOVERS
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.changeovers import EMPTY_ACTUAL_BACKGROUND, SideOccupancy
    from core.services.workbench.facts.decision_metrics import metric_definitions
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.run.decision import decision_history_candidate, materialize_enriched
    from core.services.workbench.run.decision_source import AdmittedDecisionQuery, DecisionSource
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case = candidate_case
    run_ref, candidates = compute_two_objectives(case)
    candidate_ref = candidates[-1]
    keys = [row["key"] for row in metric_definitions()]
    windows = [
        LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0), end_inclusive=False),
        LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 10, 0, 0), end_inclusive=False),
        LocalWindow(datetime(2026, 9, 9, 0, 0), datetime(2026, 9, 11, 0, 0), end_inclusive=False),
    ]
    with TransactionManager(case.conn).transaction():
        store = CandidateStore(case.conn)
        sources = [
            DecisionSource(store, run_ref, admitted_query=AdmittedDecisionQuery(
                comparison_mode="candidates", reference_candidate_ref=None, selected_candidate_ref=candidate_ref,
                window=window, resource_view="full_candidate"))
            for window in windows
        ]
        for source in sources:
            materialize_enriched(source, [candidate_ref], metric_keys=keys)
    expected = [decision_history_candidate(source, metric_keys=keys) for source in sources]
    assert expected[0] != expected[2]
    calls = Counter()

    def counting(owner, name, label):
        original = getattr(owner, name)

        def wrapper(self, *args, **kwargs):
            calls[label(*args, **kwargs)] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    counting(WorkbenchRunRepository, "decision_read_model", lambda run, fields: ("run", tuple(fields)))
    counting(WorkbenchRunRepository, "candidate_read_models", lambda run, fields=("summary",): ("all", tuple(fields)))
    counting(WorkbenchRunRepository, "candidate_read_model", lambda ref, fields: (ref, tuple(fields)))
    counting(SideOccupancy, "__init__", lambda value: "decode occupancy")
    counting(SideOccupancy, "changeover_input",
             lambda background: ("changeover input", background is EMPTY_ACTUAL_BACKGROUND))
    frames, original_project = Counter(), KernelSession.project

    def count_frames(self, request):
        frames[bool(request.output_mask & BIT_CHANGEOVERS)] += 1
        return original_project(self, request)

    monkeypatch.setattr(KernelSession, "project", count_frames)
    with TransactionManager(case.conn).transaction():
        reader = HistoryReader(case.conn, common_window=None)
        for window in windows:
            materialize_enriched(reader.run_source(run_ref, candidate_ref, window=window), [candidate_ref],
                                 metric_keys=keys)
    actual = [reader.decision(run_ref, window, candidate_ref=candidate_ref, metric_keys=keys) for window in windows]

    assert actual == expected
    # 窗口无关的运行事实由三个时间窗共用，各只读一次：表头、受理上下文与成员、受理日历、候选摘要与按需投影、
    # 所选候选的紧凑占用及其换型输入；本运行没有实际背景，``actual_background_json`` 一次也不读。
    assert calls == {
        ("run", ("header", "context", "memberships")): 1,
        ("run", ("calendar",)): 1,
        ("all", ("summary",)): 1,
        (candidate_ref, ("preparation",)): 1,
        (candidate_ref, ("occupancy",)): 1,
        "decode occupancy": 1,
        ("changeover input", True): 1,
    }
    # 三个时间窗的换型扫描在事务外合成内核的一帧。
    assert frames[True] == 1


@pytest.mark.parametrize("base", ["official", "candidate"])
def test_saved_trial_batch_scope_points_to_its_source_batches(trial_case, base):
    """试调的输入不记批次清单：正式采用的试调方案在条件对照里，批次范围的凭据指向来源的批次表，每个所选批次成员指向
    这一批在来源里的原样。"""
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history_entries.conditions import production_conditions
    from core.services.workbench.history_entries.conditions_source import ConditionSource
    from core.services.workbench.history_entries.packets import TrialPacket
    from tests.workbench.trial_adoption_support import INTENT
    from tests.workbench.trial_adoption_support import service as trial_adoption_service
    from tests.workbench.trial_support import candidate, create, load_verified_scenario, official
    from tests.workbench.trial_support import service as trial_service

    case = trial_case
    draft = create(case, official(case) if base == "official" else candidate(case))
    saved = trial_service(case.conn).save(draft["draft_ref"], {"name": "批次范围"}, draft["write_context"]["write_token"],
                                          "trial-save-scope-0001")["data"]
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "trial-adopt-scope-0001", INTENT)
    assert adopted["result"] == "committed", adopted
    case.conn.execute("BEGIN")
    with candidate_read_snapshot(case.conn):
        scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    case.conn.rollback()
    packet = TrialPacket(saved["scenario_ref"], scenario.saved, scenario.head, scenario.rows, scenario.origin)
    window = LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0), end_inclusive=False)
    members = [row for row in compare_conditions(packet, packet, window)["conditions"]["rows"]
               if row["field"] == "batch_member"]
    batch_ref = scenario.rows[0]["original"]["batch_ref"]
    assert [(row["entity"]["key"], row["before"]["source"]["path"], row["after"]["source"]["path"]) for row in members] == [
        (batch_ref, "rows[0].original.batch", "rows[0].original.batch")]
    source = ConditionSource(packet)
    known, path, origin, _reason = production_conditions(source)[0].families["selected_batches"]
    if base == "official":
        expected = {"kind": "trial", "ref": saved["scenario_ref"], "path": "head.admission.facts.tables.Batches"}
    else:
        run_ref = scenario.head["admission"]["source"]["run_ref"]
        expected = {"kind": "run", "ref": run_ref, "path": "capture.facts.tables.Batches"}
    assert known is True and source.source(path, origin) == expected


def test_history_read_projects_only_after_its_read_snapshot_from_sealed_sources(history_case, monkeypatch):
    """历史读取：读快照里只做目录查询与各部分的读取步骤；条目指标、条件与配置对照、趋势都在快照结束后投影，期间没有任何
    SQLite 事务，读取器已封存（投影再查库直接报错）。"""
    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.history import queries as history_queries

    case, refs = history_case, history_case.history_refs
    experiment, _ = clone_run(case, "2026-09-11T12:00:00", change_artifact=lambda value: value.update(search_depth_tier="fast"))
    names = ("project_entry", "condition_pair", "configuration_pair", "trend_projection")
    projected = []
    for name in names:
        def call(reader, *args, _name=name, _original=getattr(history_queries, name), **kwargs):
            sealed = pytest.raises(RuntimeError, lambda: reader.store)
            assert "历史读快照已关闭" in str(sealed.value)
            projected.append((_name, has_active_transaction_on_current_thread()))
            return _original(reader, *args, **kwargs)

        monkeypatch.setattr(history_queries, name, call)
    client = api(case)
    data = read(client, comparison="same_conditions", reference_run_ref=refs["run_ref"],
                selected_entry_ref="run:" + experiment, metric_keys=["overdue_count", "makespan_hours"])["data"]
    assert data["selection"]["entry"] is not None and data["selection"]["reference"] is not None
    assert len(data["trend"]["points"]) >= 2 and data["comparison"]["conditions"]["rows"]
    assert {name for name, _active in projected} == set(names)
    assert not any(active for _name, active in projected), projected


def test_three_saved_sources_preserve_events_and_result_identity_on_two_timelines(history_case):
    from core.models.workbench_run_receipt import FailedReceipt
    from core.services.workbench.facts.candidate_facts import admit_generation_facts
    from core.services.workbench.facts.candidate_store import decode_capture_row
    from core.services.workbench.run.terminal import prepare_terminal_without_results, record_terminal_without_results
    from core.shared.refs import new_ref
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case, refs = history_case, history_case.history_refs
    queued = case.accept(key="history-queued-run-0001")["run_ref"]
    failed = case.accept(key="history-failed-run-0001")["run_ref"]
    repo = WorkbenchRunRepository(case.conn)
    repo.claim(failed, new_ref(), "2026-09-10T12:00:01")
    case.conn.commit()
    client = api(case)
    with retained(case.conn):
        running_view = read(client, timeline="run", state="running")["data"]
        assert running_view["totals"] == {"run": 4, "official": 3, "filtered": 1}
        assert len(running_view["entries"]) == 1
        assert running_view["entries"][0]["identity"]["run_ref"] == failed
        assert running_view["entries"][0]["state"] == "running"
        assert running_view["entries"][0]["times"]["started_at"] == "2026-09-10T12:00:01"
    failure = FailedReceipt("failed", {"code": "fixture_saved_failure", "message": "Saved worker failure"}, None)
    failed_row = repo.get(failed)
    capture = decode_capture_row(failed, failed_row)
    record_terminal_without_results(case.conn, prepare_terminal_without_results(
        failed_row, capture, admit_generation_facts(capture), failure, "2026-09-10T12:00:02"
    ))
    case.conn.commit()
    with retained(case.conn):
        runs = read(
            client,
            timeline="run",
            state="complete",
            metric_keys=[
                "overdue_count",
                "total_tardiness_hours",
                "makespan_hours",
                "elapsed_seconds",
                "changed_operation_count",
                "machine_change_count",
            ],
        )["data"]
        official = read(client, timeline="official", order="asc")["data"]
        assert runs["totals"] == {"run": 4, "official": 3, "filtered": 2}
        assert official["totals"] == {"run": 4, "official": 3, "filtered": 3}
        complete = {row["identity"]["run_ref"]: row for row in runs["entries"]}
        assert complete.keys() == {refs["run_ref"], refs["second_run_ref"]}
        assert complete[refs["run_ref"]]["identity"]["candidate_ref"] == refs["candidate_ref"]
        assert complete[refs["run_ref"]]["metrics"]["changed_operation_count"]["value"] == 0
        assert complete[refs["run_ref"]]["metrics"]["machine_change_count"]["value"] == 0
        by_ref = {row["entry_ref"]: row for row in official["entries"]}
        for prefix, run_key in (("candidate", "run_ref"), ("second_candidate", "second_run_ref")):
            event = by_ref["adoption:" + refs[prefix + "_receipt_ref"]]
            assert event["source_kind"] == "candidate_adoption"
            assert event["identity"]["run_ref"] == refs[run_key]
            assert event["identity"]["candidate_ref"] == refs[prefix + "_ref"]
            assert event["identity"]["plan_ref"] == refs[prefix + "_plan_ref"]
            assert event["identity"]["plan_version"] == refs[prefix + "_version"]
        trial = by_ref["adoption:" + refs["trial_receipt_ref"]]
        assert trial["source_kind"] == "trial_adoption"
        assert trial["identity"]["scenario_ref"] == refs["scenario_ref"]
        assert trial["identity"]["draft_ref"] == refs["draft_ref"]
        assert trial["identity"]["run_ref"] is None and trial["identity"]["candidate_ref"] is None
        assert trial["identity"]["plan_ref"] == refs["trial_plan_ref"]
        trial_gantt = next(row for row in trial["navigation"] if row["view"] == "gantt")
        assert trial_gantt["enabled"] and trial_gantt["context"] == {"plan_ref": refs["trial_plan_ref"]}
        unfinished = read(client, timeline="run", state="queued", selected_entry_ref="run:" + queued)["data"]["selection"]["entry"]
        assert unfinished["identity"]["run_ref"] == queued and unfinished["source"]["state"] == "unavailable"
        run_link = next(row for row in unfinished["navigation"] if row["view"] == "run")
        assert run_link["enabled"] and run_link["context"] == {"run_ref": queued}
        for state, ref in (("queued", queued), ("failed", failed)):
            entry = read(client, timeline="run", state=state, selected_entry_ref="run:" + ref,
                metric_keys=["expected_operation_count", "scheduled_operation_count", "machine_available_hours"])["data"]["selection"]["entry"]
            expected = entry["metrics"]["expected_operation_count"]
            assert expected["value"] == entry["scope"]["operation_count"] == 1
            assert expected["state"] == "complete" and expected["unknown_count"] == 0
            assert expected["member_unit"] == "operation"
            assert not {"covered_batch_refs", "covered_operation_refs", "covered_resource_refs"}.intersection(expected)
            assert "batch_refs" not in entry["scope"] and "operation_refs" not in entry["scope"]
            assert entry["scope"]["batch_quantity"]["member_unit"] == "batch"
            assert "covered_batch_refs" not in entry["scope"]["batch_quantity"]
            assert entry["reading_context"]["resource_window"]["cohort"] == {"machine_count": None, "operator_count": None}
            assert entry["metrics"]["scheduled_operation_count"]["value"] is None
            assert entry["metrics"]["scheduled_operation_count"]["member_unit"] == "record"
            assert entry["metrics"]["machine_available_hours"]["value"] is None
            assert entry["metrics"]["machine_available_hours"]["member_unit"] == "record"
        assert set(by_ref) == {"adoption:" + refs[key] for key in ("candidate_receipt_ref", "second_candidate_receipt_ref", "trial_receipt_ref")}
        for row in runs["entries"] + official["entries"]:
            assert set(row["times"]) == {"accepted_at", "started_at", "finished_at", "adopted_at", "committed_at_utc", "schedule_time"}
        assert client.get(BASE, query_string={"timeline": "invalid"}).status_code == 422


def test_saved_production_conditions_and_metric_gates_keep_algorithm_experiments_separate(history_case, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.candidate_facts import GenerationFacts
    from core.services.workbench.facts.run_history_projection import admitted_run_input
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history.metric_gate import gate_history_metric
    from core.services.workbench.history.projection import reason
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries import conditions as condition_module
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.history_entries.conditions import (
        _compare,
        _materials,
        _Projection,
        analyze_prepared_history_conditions,
        compare_history_configurations,
        materialize_history_conditions,
    )
    from core.services.workbench.history_entries.conditions_source import ConditionSource
    from core.services.workbench.history_entries.packets import EmptyComparisonPacket

    case, refs = history_case, history_case.history_refs
    experiment, _ = clone_run(case, "2026-09-11T12:00:00", change_artifact=lambda value: value.update(search_depth_tier="fast"))
    changed, _ = clone_run(case, "2026-09-12T12:00:00", change_input=lambda value: value.update(ready_check=False))
    for day in range(13, 25):
        clone_run(case, "2026-09-" + str(day) + "T12:00:00")
    client = api(case)
    query = {"comparison": "same_conditions", "reference_run_ref": refs["run_ref"],
             "selected_entry_ref": "run:" + experiment, "metric_keys": ["overdue_count", "makespan_hours"]}
    with retained(case.conn):
        reference_only = read(client, comparison="same_conditions", reference_run_ref=refs["run_ref"],
                              metric_keys=query["metric_keys"])["data"]
        assert reference_only["selection"]["entry"] is None
        assert reference_only["selection"]["reference"]["identity"]["run_ref"] == refs["run_ref"]
        assert reference_only["entries"] and reference_only["comparison"]["conditions"]["state"] == "unknown"
        # 没选实际条目的一侧没有保存来源可指，评分依据记为未记录。
        empty = {"kind": "empty", "ref": None, "path": None}
        empty_objective = reference_only["comparison"]["objective"]["after"]
        assert empty_objective["present"] is False and empty_objective["state"] == "unknown" and empty_objective["value"] is None
        assert empty_objective["source"] == empty
        assert empty_objective["reason"]["code"] == "objective_basis_not_recorded"
        # 单边选择：没选的一侧每格都指向空来源，各分类的“保存资料”行写明缺哪一项（只选基准缺实际条目，只选实际条目缺基准）。
        for side, payload, missing in (
            ("after", reference_only, "selection_required"),
            ("before", read(client, comparison="same_conditions", selected_entry_ref="run:" + experiment,
                            metric_keys=query["metric_keys"])["data"], "reference_required"),
        ):
            comparison = payload["comparison"]
            rows = comparison["conditions"]["rows"] + comparison["configurations"]["rows"]
            assert rows and all(row[side]["source"] == empty for row in rows)
            reasons = {row[side]["reason"]["code"] for row in comparison["conditions"]["rows"]
                       if row["entity"]["key"] == row["category"]}
            assert reasons == {missing}
            assert comparison["objective"][side]["present"] is False and comparison["objective"][side]["state"] == "unknown"
            assert comparison["objective"][side]["source"] == empty
            assert comparison["objective"][side]["reason"]["code"] == "objective_basis_not_recorded"
        assert all(row["state"] == "unavailable" and row["value"] is None
                   for row in reference_only["comparison"]["metric_deltas"].values())
        counts = {key: Counter() for key in ("source", "production", "experiments", "config_compare")}
        calendar_calls = Counter()
        source_init, production, experiments = ConditionSource.__init__, condition_module.production_conditions, condition_module._experiments
        calendar = condition_module._calendar
        real_compare_configs = condition_module.compare_history_configurations

        def count_source(self, packet):
            counts["source"][(packet.kind, packet.ref)] += 1
            return source_init(self, packet)

        def count_production(source):
            counts["production"][(source.kind, source.ref)] += 1
            return production(source)

        def count_calendar(projection, resources, known, window):
            source = projection.source
            calendar_calls[(source.kind, source.ref, window)] += 1
            return calendar(projection, resources, known, window)

        def count_experiments(source, packet):
            counts["experiments"][(source.kind, source.ref)] += 1
            return experiments(source, packet)

        def count_config_compare(before_prep, after_prep):
            counts["config_compare"][(before_prep["source"].ref, after_prep["source"].ref)] += 1
            return real_compare_configs(before_prep, after_prep)

        with monkeypatch.context() as checks:
            checks.setattr(ConditionSource, "__init__", count_source)
            checks.setattr(condition_module, "production_conditions", count_production)
            checks.setattr(condition_module, "_calendar", count_calendar)
            checks.setattr(condition_module, "_experiments", count_experiments)
            checks.setattr(history_projection_mod, "compare_history_configurations", count_config_compare)
            equal_payload = read(client, **query)
            equal = equal_payload["data"]
            assert len(equal["trend"]["points"]) == 16
            points_by_ref = {pt["entry_ref"]: pt for pt in equal["trend"]["points"]}
            # 第二次运行以试调采用的正式计划为执行基线，生产条件与参照运行不同。
            second = "run:" + refs["second_run_ref"]
            assert points_by_ref["run:" + changed]["condition_state"] == "different"
            assert points_by_ref[second]["condition_state"] == "different"
            assert all(
                pt["condition_state"] == "equal"
                for ref_key, pt in points_by_ref.items()
                if ref_key not in ("run:" + changed, second)
            )
            # Default 7d window uses precomputed digests in O(1); only the 2 selected pair entries load ConditionSource.
            assert sum(counts["source"].values()) == sum(counts["production"].values()) == sum(counts["experiments"].values()) == 2
            assert sum(counts["config_compare"].values()) == 1
            assert sum(calendar_calls.values()) == 2
            assert set(counts["source"]) == {("run", refs["run_ref"]), ("run", experiment)}
            next_request = read(client, **query)["data"]
            assert next_request == equal
            assert sum(counts["source"].values()) == sum(counts["production"].values()) == sum(counts["experiments"].values()) == 4
            assert sum(counts["config_compare"].values()) == 2
            for values in counts.values():
                values.clear()
            calendar_calls.clear()
            custom_window = read(client, **dict(query, resource_window_days=14))["data"]
            custom_points = {pt["entry_ref"]: pt for pt in custom_window["trend"]["points"]}
            assert custom_points["run:" + changed]["condition_state"] == "different"
            # Static digest inequality short-circuits custom-window ConditionSource/calendar loading for `changed`.
            assert ("run", changed) not in counts["source"]
            assert ("run", refs["second_run_ref"]) not in counts["source"]
            assert sum(counts["source"].values()) == 14
            # 14d 趋势门禁 0 次额外构造或对比算法配置行，仅选中对照对执行 1 次配置对比且明细完整。
            assert sum(counts["experiments"].values()) == 2
            assert set(counts["experiments"]) == {("run", refs["run_ref"]), ("run", experiment)}
            assert dict(counts["config_compare"]) == {(refs["run_ref"], experiment): 1}
            assert custom_window["comparison"]["configurations"] == equal["comparison"]["configurations"]
            for values in counts.values():
                values.clear()
            calendar_calls.clear()
            cfg_csv = client.get(
                BASE + "/export",
                query_string=dict(
                    query,
                    metric_keys=",".join(query["metric_keys"]),
                    snapshot_ref=equal_payload["meta"]["snapshot_ref"],
                    format="csv",
                    section="configurations",
                ),
            )
            assert cfg_csv.status_code == 200, cfg_csv.get_data(as_text=True)
            assert sum(counts["production"].values()) == 0 and sum(calendar_calls.values()) == 0
            assert sum(counts["source"].values()) == sum(counts["experiments"].values()) == 2
            cfg_rows = list(csv.reader(io.StringIO(cfg_csv.data.decode("utf-8-sig"))))
            cfg_header, cfg_body = cfg_rows[0], cfg_rows[1:]
            assert len(cfg_body) == len(equal["comparison"]["configurations"]["rows"])
            field_idx, state_idx = cfg_header.index("字段"), cfg_header.index("对照状态")
            assert [(row[field_idx], row[state_idx]) for row in cfg_body] == [
                (row["field"], row["state"]) for row in equal["comparison"]["configurations"]["rows"]
            ]
        assert equal["comparison"]["conditions"]["state"] == "equal"
        assert equal["comparison"]["configurations"]["state"] == "different"
        # 算法实验设置：原保存的排产配置、本次优化策略和搜索深度、实际所选方案的参数与策略参数。
        settings_rows = equal["comparison"]["configurations"]["rows"]
        assert {row["entity"]["key"] for row in settings_rows} == {"archived_settings", "run_options", "chosen", "used_params"}
        assert {row["field"] for row in settings_rows if row["entity"]["key"] == "run_options"} == {
            "primary_objective", "target_objectives", "search_depth_tier"}
        assert {row["field"] for row in settings_rows if row["entity"]["key"] == "chosen"} == {
            "algo_mode", "objective_name", "search_depth_tier", "sort_strategy", "dispatch_mode"}
        assert equal["comparison"]["objective"]["state"] == "equal"
        assert equal["selection"]["reference"]["identity"]["run_ref"] == refs["run_ref"]
        delta = equal["comparison"]["metric_deltas"]["overdue_count"]
        assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal"
        different = read(client, **dict(query, selected_entry_ref="run:" + changed))["data"]
        assert different["comparison"]["conditions"]["state"] == "different"
        assert different["comparison"]["conditions"]["summary"]["different"] > 0
        states = [row["state"] for row in different["comparison"]["conditions"]["rows"]]
        assert states[0] == "different"
        assert states == sorted(states, key={"different": 0, "unknown": 1, "equal": 2}.__getitem__)
        assert different["comparison"]["conclusion"]["state"] == "different_conditions"
        from core.services.workbench.history.queries import read_history_all

        assert equal["selection"]["reference"]["metrics"]["makespan_hours"]["member_unit"] == "record"
        assert "covered_operation_refs" not in equal["selection"]["reference"]["metrics"]["makespan_hours"]
        assert equal["selection"]["reference"]["metrics"]["overdue_count"]["member_unit"] == "batch"
        assert "covered_batch_refs" not in equal["selection"]["reference"]["metrics"]["overdue_count"]
        internal_equal, _ = read_history_all(case.conn, query, bind_snapshot=lambda scope, state: scope)
        before = internal_equal["selection"]["reference"]["metrics"]["makespan_hours"]
        after = internal_equal["selection"]["entry"]["metrics"]["makespan_hours"]
        definition = next(row for row in equal["metric_definitions"] if row["key"] == "makespan_hours")
        for field, value, state in (("metric_version", "another-saved-version", "different_version"),
                                   ("unit", "another-saved-unit", "different_version"),
                                   ("scope", "another-saved-scope", "different_coverage"),
                                   ("covered_operation_refs", ["e" * 48], "different_coverage")):
            altered = deepcopy(after)
            altered[field] = value
            gated = gate_history_metric(definition, before, altered, production_state="equal", objective_state="equal")
            assert gated["state"] == state and gated["value"] is None
        assert len(before["covered_operation_refs"]) == len(after["covered_operation_refs"]) == 1
        objective = gate_history_metric(definition, before, after, production_state="equal", objective_state="different")
        assert objective["state"] == "different_objective" and objective["value"] is None
        with TransactionManager(case.conn).transaction(), candidate_read_snapshot(case.conn):
            _, _, anchors = read_history_snapshot_context(
                case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + refs["run_ref"]]
            )
            packet = HistoryReader(case.conn, common_window=None).read(anchors["run:" + refs["run_ref"]])
        window = LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0), end_inclusive=False)
        for values in counts.values():
            values.clear()
        calendar_calls.clear()
        other_window = LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 10, 16, 0), end_inclusive=False)
        with monkeypatch.context() as checks:
            checks.setattr(ConditionSource, "__init__", count_source)
            checks.setattr(condition_module, "production_conditions", count_production)
            checks.setattr(condition_module, "_calendar", count_calendar)
            checks.setattr(condition_module, "_experiments", count_experiments)
            # 两个窗口的换型扫描在读事务里登记，条件在事务外投影。
            with TransactionManager(case.conn).transaction():
                reader = HistoryReader(case.conn, common_window=None)
                for scanned in (window, other_window):
                    reader.materialize_condition_pair(packet, packet, scanned)
            source = reader.condition_source(packet)
            assert not counts["production"] and not calendar_calls
            alias = replace(packet)
            assert reader.condition_source(alias) is source
            side, same = reader.condition_pair(packet, alias, window)
            same_window = LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0), end_inclusive=False)
            assert same is side and all(item is side for item in reader.condition_pair(alias, packet, same_window))
            saved_rows, saved_families = deepcopy(side["conditions"].rows), deepcopy(side["conditions"].families)
            before_side, after_side, cond_analysis = analyze_prepared_history_conditions(side, side)
            materialize_history_conditions(
                before_side, after_side, cond_analysis, condition_page=1, condition_size=20, all_rows=True
            )
            assert side["conditions"].rows == saved_rows and side["conditions"].families == saved_families
            assert side["prepared"]["configurations"] is None and not counts["experiments"]
            other_side, _ = reader.condition_pair(packet, packet, other_window)
            compare_history_configurations(side["prepared"], other_side["prepared"])
            assert (
                other_side is not side
                and other_side["prepared"] is side["prepared"]
                and side["prepared"]["configurations"] is not None
            )
            assert sum(counts["source"].values()) == sum(counts["experiments"].values()) == sum(counts["production"].values()) == 1
            assert sum(calendar_calls.values()) == 2 and set(calendar_calls.values()) == {1}
            assert side["conditions"].rows == saved_rows and side["conditions"].families == saved_families
            assert any(key[0] == "calendar_downtime" and "2026-09-10" in key[1] for key in other_side["conditions"].rows)
            assert not any(key[0] == "calendar_downtime" and "2026-09-10" in key[1] for key in side["conditions"].rows)
            without_result = replace(packet, candidate=None, raw_tasks=None)
            assert reader.condition_source(without_result) is not source
            assert reader.condition_source(
                EmptyComparisonPacket(reason("reference_required", "请选择明确基准运行。"))
            ) is not reader.condition_source(EmptyComparisonPacket(reason("selection_required", "请选择实际历史条目。")))
        saved_selection = packet.receipt.selection
        primary = saved_selection["primary_objective"]
        saved_objective = compare_conditions(packet, packet, window)["objective"]["before"]
        assert saved_objective["source"]["path"] == "receipt.selection"
        assert saved_objective["value"] == {"name": primary, "field_order": saved_selection["objective_field_order"][primary]}
        # 物料齐套规则提交时可省，规范后的排产输入总带上，存下的排产记录也就总有这一项。
        assert packet.capture["input"].settings["material_strategy"] == "strict"
        metadata_capture = deepcopy(packet.capture)
        metadata_capture.pop("run_ref", None)
        facts = metadata_capture["facts"]
        for name in ("Batches", "BatchOperations", "SchemaVersion", "ScheduleConfig"):
            columns = facts["columns"][name]
            for row in facts["tables"][name]:
                for field in ("created_at", "updated_at"):
                    if field in columns:
                        row[columns.index(field)] = "2026-09-12T23:59:59"
                if name == "ScheduleConfig" and row[columns.index("config_key")] == "priority_weight":
                    row[columns.index("config_value")] = "0.7"
        metadata = replace(packet, capture=metadata_capture, facts=GenerationFacts(metadata_capture),
                           ref="7" * 48)
        compared = compare_conditions(packet, metadata, window)
        assert compared["conditions"]["state"] == "equal"
        assert compared["configurations"]["state"] == "different"
        mapping = {packet.capture["input"].settings["batch_refs"][0]: "e" * 48,
                   packet.raw_tasks[0]["operation_ref"]: "f" * 48}

        def replace_members(value: Any) -> Any:
            if isinstance(value, dict):
                return {mapping.get(key, key): replace_members(item) for key, item in value.items()}
            if isinstance(value, list):
                return [replace_members(item) for item in value]
            return mapping.get(value, value) if isinstance(value, str) else value

        members_capture = replace_members(deepcopy(packet.capture))
        members_capture["input"] = admitted_run_input(replace_members(packet.capture["input"].settings))
        members_capture.pop("run_ref", None)
        members = replace(packet, capture=members_capture, facts=GenerationFacts(members_capture),
                          candidate=replace_members(deepcopy(packet.candidate)),
                          raw_tasks=replace_members(deepcopy(packet.raw_tasks)))
        compared = compare_conditions(packet, members, window)
        assert compared["conditions"]["state"] == "different"
        scope = [row for row in compared["conditions"]["rows"] if row["category"] == "scope"]
        for field in ("batch_member", "operation_member"):
            previous = {row["entity"]["key"] for row in scope if row["field"] == field and row["before"]["value"] is True}
            current = {row["entity"]["key"] for row in scope if row["field"] == field and row["after"]["value"] is True}
            assert len(previous) == len(current) == 1 and previous != current
        # 运行的批次范围凭据是它受理的输入清单：两侧各缺对方的那一批，也都指向自己的这份清单。
        assert {side["source"]["path"] for row in scope if row["field"] == "batch_member"
                for side in (row["before"], row["after"])} == {"capture.input.batch_refs"}
        arrival_tables = {"BatchMaterials": [{"id": 1, "batch_id": "B0", "material_id": "M0",
            "required_qty": 1, "available_qty": 1, "ready_status": "yes",
            "reviewed_batch_quantity": None, "quantity_review_required": 0}],
            "BatchMaterialStages": [], "Suppliers": [],
            "BatchMaterialArrivals": [{"requirement_id": 1, "arrival_date": "2026-09-10", "quantity": quantity}
                                     for quantity in (0.1, 0.2, 0.3)]}
        stub: Any = SimpleNamespace(table=lambda name: arrival_tables.get(name), original_table=lambda name: [],
            entity_refs={("material", "M0"): "a" * 48, ("batch", "B0"): "c" * 48},
            source=lambda path, origin="environment": {"kind": "run", "ref": refs["run_ref"], "path": path})
        original, reversed_rows = _Projection(stub), _Projection(stub)
        _materials(original, {"c" * 48: {"batch_id": "B0"}}, {})
        arrival_tables["BatchMaterialArrivals"].reverse()
        _materials(reversed_rows, {"c" * 48: {"batch_id": "B0"}}, {})
        arrivals = _compare(original, reversed_rows, (("materials_outsource", "物料与外协"),))
        quantity = next(row for row in arrivals["rows"] if row["field"] == "quantity")
        assert quantity["before"]["value"] == quantity["after"]["value"] == 0.6
        reviewed = next(row for row in arrivals["rows"] if row["field"] == "reviewed_quantity")
        assert reviewed["state"] == "equal" and reviewed["before"]["present"] is True
        assert reviewed["before"]["state"] == "known" and reviewed["before"]["value"] is None
        assert arrivals["state"] == "equal"
        token = condition_module._condition_token  # 比较值带类型标签：整值浮点与整数同值，0、False、空值与文字 "0" 各是各的。
        assert token(1) == token(1.0) and len({token(value) for value in (0, False, None, "0")}) == 4

        # 设备清空工种后，未登记技能的人员在这台设备上的既有授权、主次和等级仍参与比较：
        # “授权算不算数”与“设备能做哪些工种”是两个问题，工种集合为空不丢授权。
        assert not any(row["operator_id"] == "O1" for row in packet.facts.table("OperatorSkill"))
        assert not any(row["operator_id"] == "O1" and row["skills_declared"] == 1
                       for row in packet.facts.table("WorkbenchOperatorProfiles"))
        cleared_capture = deepcopy(packet.capture)
        cleared_facts = cleared_capture["facts"]
        machine_column = cleared_facts["columns"]["MachineOpTypes"].index("machine_id")
        cleared_facts["tables"]["MachineOpTypes"] = [
            row for row in cleared_facts["tables"]["MachineOpTypes"] if row[machine_column] != "M1"]
        cleared = replace(packet, capture=cleared_capture, facts=GenerationFacts(cleared_capture),
                          ref="d" * 48)
        m1_ref, o1_ref = packet.facts.entity_refs[("machine", "M1")], packet.facts.entity_refs[("operator", "O1")]
        cleared_rows = [row for row in compare_conditions(packet, cleared, window)["conditions"]["rows"]
                        if row["category"] == "resource_qualifications" and row["entity"]["key"].startswith(m1_ref + ":")]
        [work_type] = [row for row in cleared_rows if row["field"] == "work_type_ref"]
        assert work_type["state"] == "different" and work_type["after"]["present"] is False
        authorization = {row["field"]: row for row in cleared_rows if row["entity"]["key"] == m1_ref + ":operator:" + o1_ref}
        assert set(authorization) == {"authorization", "is_primary", "skill_rank"}
        assert all(row["state"] == "equal" and row["after"]["present"] is True for row in authorization.values())
        assert authorization["authorization"]["after"]["value"] is True


def test_saved_external_operation_requirements_are_known_empty_and_keep_the_static_digest(trial_case):
    """外协按保存的周期安排，没有厂内标准工时：真实排产存下的外协工序，准备与单件两项在条件对照里都是已知为空、两侧相同；
    厂内工序照常按标准工时比较。静态条件都已知，历史目录照常给出静态与日历摘要。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.duration import DAY_US
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests
    from core.services.workbench.history_entries.metric_window import history_window_bounds
    from core.services.workbench.run.worker import WorkbenchRunWorker

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('XS1','Supplier',?)", (2 * DAY_US,))
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
                      "VALUES ('P1',2,'XT','Heat treatment','external','XS1',?)", (2 * DAY_US,))
    external = case.operation(seq=2, op_type_id="XT", op_type_name="Heat treatment", source="external", supplier_id="XS1",
                              setup_us=None, unit_us=None, ext_us=2 * DAY_US, machine_id=None, operator_id=None)
    case.conn.commit()
    run_ref = case.accept()["run_ref"]
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(run_ref, admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    with TransactionManager(case.conn).transaction(), candidate_read_snapshot(case.conn):
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + run_ref]
        )
        packet = HistoryReader(case.conn, common_window=None).read(anchors["run:" + run_ref])
    window = history_window_bounds(packet)
    rows = [row for row in compare_conditions(packet, packet, window)["conditions"]["rows"]
            if row["category"] == "requirements" and row["field"] in ("setup_hours", "unit_hours")]
    by_operation = {(row["entity"]["key"], row["field"]): row for row in rows}
    internal_ref, external_ref = operation_ref(case, case.op_id), operation_ref(case, external)
    assert set(by_operation) == {(ref, field) for ref in (internal_ref, external_ref) for field in ("setup_hours", "unit_hours")}
    assert all(row["state"] == "equal" for row in rows)
    for field in ("setup_hours", "unit_hours"):
        saved = by_operation[(external_ref, field)]["before"]
        assert saved["state"] == "known" and saved["value"] is None
    assert by_operation[(internal_ref, "unit_hours")]["before"]["value"] == 1
    _, static_digest, calendar_digest = extract_entry_condition_digests(packet, window)
    assert static_digest is not None and calendar_digest is not None


def test_shared_resource_window_uses_saved_capacity_and_keeps_missing_capacity_unknown(history_case, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.history.metrics import _trial
    from core.services.workbench.history_entries.packets import TrialPacket
    from tests.workbench.trial_support import changed as changed_draft
    from tests.workbench.trial_support import create, load_verified_scenario
    from tests.workbench.trial_support import service as trial_service

    case, refs = history_case, history_case.history_refs
    period_index = [row[1] for row in case.conn.execute("PRAGMA table_info(WorkbenchCalendarDefaults)")].index("periods_json")

    def half_shift(facts):
        row = facts["tables"]["WorkbenchCalendarDefaults"][0]
        if isinstance(row, dict):
            row["periods_json"] = '[{"start":"08:00","end":"12:00","day_offset":0}]'
        else:
            row[period_index] = '[{"start":"08:00","end":"12:00","day_offset":0}]'

    changed, _ = clone_run(case, "2026-09-11T12:00:00", change_facts=half_shift)
    client = api(case)
    query = {"reference_run_ref": refs["run_ref"], "selected_entry_ref": "run:" + changed,
             "comparison": "same_conditions", "range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T16:00:00",
             "metric_keys": ["machine_available_hours", "machine_occupied_hours", "machine_utilization_ratio",
                             "operator_available_hours", "operator_occupied_hours", "operator_utilization_ratio", "makespan_hours"]}
    with retained(case.conn):
        data = read(client, **query)["data"]
        before, after = data["selection"]["reference"], data["selection"]["entry"]
        assert data["resource_window"]["mode"] == "absolute" and data["resource_window"]["boundary"] == "half_open"
        for entry in (before, after):
            window = entry["reading_context"]["resource_window"]
            assert window["start"] == query["range_start"] and window["end"] == query["range_end"]
            assert window["time_basis"] == "factory_local"
        assert before["reading_context"]["resource_window"]["cohort"] == after["reading_context"]["resource_window"]["cohort"]
        assert set(before["reading_context"]["resource_window"]["cohort"]) == {"machine_count", "operator_count"}
        for kind in ("machine", "operator"):
            count = before["reading_context"]["resource_window"]["cohort"][kind + "_count"]
            assert count > 0
            for entry, hours in ((before, 8), (after, 4)):
                metrics = entry["metrics"]
                assert metrics[kind + "_available_hours"]["member_unit"] == kind
                assert "covered_resource_refs" not in metrics[kind + "_available_hours"]
                assert metrics[kind + "_available_hours"]["value"] == count * hours
                assert metrics[kind + "_occupied_hours"]["value"] == 3
                ratio = metrics[kind + "_utilization_ratio"]
                assert ratio["numerator_hours"] == 3 and ratio["denominator_hours"] == count * hours
                assert ratio["value"] == pytest.approx(3 / (count * hours))
        assert data["comparison"]["conditions"]["state"] == "different"
        assert any(point["range_changed"] for point in data["trend"]["points"])
        assert all(
            set(point["resource_window"]["cohort"]) == {"machine_count", "operator_count"}
            and "batch_refs" not in point["scope"] and "operation_refs" not in point["scope"]
            for point in data["trend"]["points"]
        )
        trial = read(client, **dict(query, timeline="official", selected_entry_ref="adoption:" + refs["trial_receipt_ref"]))["data"]["selection"]["entry"]
        assert trial["metrics"]["makespan_hours"]["value"] == 3
        assert trial["metrics"]["makespan_hours"]["member_unit"] == "record"
        assert trial["metrics"]["makespan_hours"]["source"]["path"] == "WorkbenchTrialScenarioRows.current_json"
        for kind in ("machine", "operator"):
            count = trial["reading_context"]["resource_window"]["cohort"][kind + "_count"]
            ratio = trial["metrics"][kind + "_utilization_ratio"]
            assert ratio["member_unit"] == kind and "covered_resource_refs" not in ratio
            assert ratio["numerator_hours"] == 3 and ratio["denominator_hours"] == count * 4
            assert ratio["value"] == pytest.approx(3 / (count * 4))
            assert ratio["source"]["path"].startswith("head.admission.facts")

    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    for machine in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine,))
    case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (1_200_000_000, case.op_id))
    second = case.operation(seq=2, op_type_id="T2", op_type_name="Drilling", unit_us=1_200_000_000)
    case.plan(5, [case.op_id, second], end="2026-09-09T09:00:00")
    update_schedule_rows(
        case.conn, 5, where="op_id = ?", params=(second,), start_time="2026-09-09T09:00:00", end_time="2026-09-09T10:00:00"
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(5)}}, key="history-windowed-switch-create")
    draft = changed_draft(case, draft, task=0, start="2026-09-09T08:00:00", key="history-windowed-switch-first")
    draft = changed_draft(case, draft, task=1, start="2026-09-09T09:00:00", key="history-windowed-switch-second")
    published = trial_service(case.conn).save(draft["draft_ref"], {"name": "Saved windowed switches"},
        draft["write_context"]["write_token"], "history-windowed-switch-save")["data"]
    scenario = load_verified_scenario(case.conn, published["scenario_ref"])
    saved = scenario.saved
    packet = TrialPacket(saved["scenario_ref"], saved, scenario.head, scenario.rows, scenario.origin)
    # 正式计划来源的试调只记下齐套规则和起止日：没记下的缺资源规则、执行规则按未知，不报存档损坏。
    planning = {
        row["field"]: row
        for row in compare_conditions(
            packet,
            packet,
            LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 10, 0), end_inclusive=False),
        )["conditions"]["rows"]
        if row["category"] == "scope" and row["entity"]["key"] == "planning"
    }
    assert {field for field, row in planning.items() if row["state"] == "unknown"} == {"missing_resource_policy", "completed_policy"}
    for field in ("missing_resource_policy", "completed_policy"):
        cell = planning[field]["before"]
        assert cell["present"] is False and cell["state"] == "unknown" and cell["value"] is None
        assert cell["source"] == {"kind": "trial", "ref": saved["scenario_ref"], "path": None}
        assert cell["reason"]["code"] == "not_recorded"
    assert planning["material_strategy"]["before"]["present"] is True and planning["material_strategy"]["before"]["value"] == "strict"
    from core.models.workbench_plan_scope import parse_local_time

    def bounds(start, end):
        return LocalWindow(parse_local_time(start), parse_local_time(end), end_inclusive=False)

    def trial_metrics(start, end, keys):
        return _trial(packet, {"start": start, "end": end, "cohort": {}}, bounds(start, end), reader=reader,
                      metric_keys=keys)[0]

    both = sorted(operation_ref(case, op_id) for op_id in (case.op_id, second))
    windows = (("2026-09-09T08:00:00", "2026-09-09T10:00:00", 1, both),
               ("2026-09-10T00:00:00", "2026-09-11T00:00:00", 0, []))
    # 读事务里登记试调当前侧两个窗口的换型扫描，事务外投影。
    with TransactionManager(case.conn).transaction():
        reader = history_reading_mod.HistoryReader(case.conn, common_window=None)
        for start, end, _expected, _members in windows:
            reader.materialize_changeover_scan(packet, bounds(start, end))
    for start, end, expected, members in windows:
        count = trial_metrics(start, end, ("type_changeover_count",))["type_changeover_count"]
        assert count.path == "WorkbenchTrialScenarioRows.current_json"
        count = count.value
        assert count["value"] == expected and count["state"] == "complete"
        assert count["scope"] == "fixed_changeover_window" and count["member_unit"] == "operation"
        assert count["covered_operation_refs"] == members and count["total_count"] == len(members)

    from core.infrastructure.kernel_session import KernelSession
    from core.infrastructure.wire_codec import BIT_CHANGEOVERS

    frames = Counter()
    original_project = KernelSession.project

    def count_frames(self, request):
        frames[bool(request.output_mask & BIT_CHANGEOVERS)] += 1
        return original_project(self, request)

    # 同一侧同一窗口的换型扫描每请求只做一次：换型指标、跨度与生产条件共用读取器这一份扫描，内核只收到一帧换型。
    monkeypatch.setattr(KernelSession, "project", count_frames)
    scoped_window = bounds("2026-09-09T08:00:00", "2026-09-09T10:00:00")
    with TransactionManager(case.conn).transaction():
        reader = history_reading_mod.HistoryReader(case.conn, common_window=None)
        reader.materialize_changeover_scan(packet, scoped_window)
    scoped = trial_metrics("2026-09-09T08:00:00", "2026-09-09T10:00:00", ["type_changeover_count", "makespan_hours"])
    reader.condition_pair(packet, packet, scoped_window)
    assert scoped["type_changeover_count"].value["value"] == 1
    assert frames[True] == 1


def test_one_history_page_keeps_every_source_s_resource_cells_in_one_occupancy_budget(history_case, monkeypatch):
    """驻留预算压到 4 格（一台资源三天窗口的整窗格加 3 个自然日格）：同一页历史里候选采用、试调采用与另一轮参考运行
    各自测资源窗口，全部索引登记在读取器的同一个驻留池里，每帧测完合计驻留不超过预算；各条目与选中比较的资源指标与
    大预算一次测完逐字段相同。"""
    from core.services.workbench.facts import resource_projection

    case, refs = history_case, history_case.history_refs
    other, _ = clone_run(case, "2026-09-11T12:00:00")
    client = api(case)
    query = {"timeline": "official", "reference_run_ref": other, "range_start": "2026-09-09T00:00:00",
             "range_end": "2026-09-12T00:00:00",
             "metric_keys": ["machine_occupied_hours", "machine_utilization_ratio", "machine_balance_cv",
                             "operator_occupied_hours", "operator_utilization_ratio", "operator_balance_cv"]}

    def page(budget):
        resident, budgets, original = [], set(), resource_projection.measure_frame

        def measure_and_count(calendar, items):
            original(calendar, items)
            pool = items[0][0].budget
            budgets.add(id(pool))
            resident.append(pool.resident_cells())

        with monkeypatch.context() as scoped:
            scoped.setattr(resource_projection, "MAX_OCCUPANCY_FRAME_CELLS", budget)
            scoped.setattr(resource_projection, "measure_frame", measure_and_count)
            with retained(case.conn):
                data = read(client, **query)["data"]
        return {"entries": data["entries"], "selection": data["selection"]}, resident, budgets

    small, small_resident, small_budgets = page(4)
    large, large_resident, _budgets = page(200000)
    assert {entry["source_kind"] for entry in small["entries"]} == {"candidate_adoption", "trial_adoption"}
    assert small["selection"]["reference"]["source"]["ref"] == other != refs["run_ref"]
    assert all(entry["metrics"]["machine_utilization_ratio"]["value"] is not None for entry in small["entries"])
    assert len(small_budgets) == 1 and max(small_resident) <= 4 < max(large_resident)
    assert small == large


def test_changeover_members_and_export_follow_the_window_not_the_whole_arrangement(history_case):
    """Each adopted run and trial counts the operations whose machine time starts in the window, read or exported."""
    case = history_case
    client = api(case)
    operation = operation_ref(case, case.op_id)
    # 自定窗口的换型：候选采用的出处是候选保存的占用，试调采用的出处是方案行的当前安排。
    paths = {"trial_adoption": "WorkbenchTrialScenarioRows.current_json", "candidate_adoption": "occupancy_json"}
    for start, end, members in (("2026-09-09T08:00:00", "2026-09-09T16:00:00", [operation]),
                                ("2026-09-10T00:00:00", "2026-09-11T00:00:00", [])):
        query = {"timeline": "official", "range_start": start, "range_end": end, "metric_keys": "type_changeover_count"}
        with retained(case.conn):
            listed = read(client, **query)
            entries = listed["data"]["entries"]
            assert {entry["source_kind"] for entry in entries} == {"candidate_adoption", "trial_adoption"}
            for entry in entries:
                count = entry["metrics"]["type_changeover_count"]
                assert (count["value"], count["state"], count["total_count"]) == (0, "complete", len(members))
                assert count["source"]["path"] == paths[entry["source_kind"]]
            response = client.get(BASE + "/export", query_string=dict(
                query, snapshot_ref=listed["meta"]["snapshot_ref"], format="csv", section="entries"))
        assert response.status_code == 200, response.get_data(as_text=True)
        rows = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"))))
        header = rows[0]
        metric_rows = {
            row[header.index("历史条目编号")]: row[header.index("指标来源字段")]
            for row in rows[1:]
            if row[header.index("记录类型")] == "指标值" and row[header.index("指标键")] == "type_changeover_count"
        }
        assert metric_rows == {entry["entry_ref"]: paths[entry["source_kind"]] for entry in entries}
        references = exported_history_references(rows[0], rows[1:])
        assert {entry["entry_ref"]: references[entry["entry_ref"], "type_changeover_count", "covered_operation_refs"]
                for entry in entries} == {entry["entry_ref"]: members for entry in entries}


def test_filtered_twenty_and_fifty_pages_export_all_native_rows_and_reject_stale_snapshot(history_case):
    case = history_case
    expected = []
    for index in range(51):
        at = (datetime(2026, 9, 13, 8) + timedelta(minutes=index)).isoformat()
        expected.append("run:" + clone_run(case, at)[0])
    outside = "run:" + clone_run(case, "2026-09-14T08:00:00")[0]
    client = api(case)
    query = {"timeline": "run", "date_from": "2026-09-13", "date_to": "2026-09-13", "state": "complete", "order": "asc",
             "metric_keys": ["overdue_count", "makespan_hours", "machine_utilization_ratio"]}
    with retained(case.conn):
        initial = read(client, **query)
        assert initial["data"]["page"]["total"] == 51
        query["snapshot_ref"] = initial["meta"]["snapshot_ref"]
        rows_by_size = {}
        for size, lengths in ((20, [20, 20, 11]), (50, [50, 1])):
            rows = []
            for page, length in enumerate(lengths, 1):
                result = read(client, **dict(query, page=page, size=size))["data"]
                assert len(result["entries"]) == length and result["page"]["total"] == 51
                rows.extend(result["entries"])
            refs = [row["entry_ref"] for row in rows]
            assert refs == expected and outside not in refs and len(set(refs)) == 51
            rows_by_size[size] = rows
        assert [row["label"] for row in rows_by_size[20]] == [row["label"] for row in rows_by_size[50]]
        entries = {row["entry_ref"]: row for row in rows_by_size[50]}
        assert entries[expected[0]]["label"] == "第3次运行"
        assert entries[expected[-1]]["label"] == "第53次运行"
        from core.services.workbench.history import queries as history_queries
        from core.services.workbench.history_entries import conditions as condition_module

        export_query = dict(query, metric_keys=",".join(query["metric_keys"]), page=2, size=20)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                history_queries,
                "condition_pair",
                lambda *_, **__: pytest.fail("CSV entries export must not compute condition comparison"),
            )
            patch.setattr(
                history_queries,
                "configuration_pair",
                lambda *_, **__: pytest.fail("CSV entries export must not compute configuration comparison"),
            )
            csv_response = client.get(BASE + "/export", query_string=dict(export_query, format="csv", section="entries"))
        assert csv_response.status_code == 200, csv_response.get_data(as_text=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                history_queries,
                "project_entry",
                lambda *_, **__: pytest.fail("CSV condition/configuration export must not project entry metrics"),
            )
            sec_res = client.get(BASE + "/export", query_string=dict(export_query, format="csv", section="conditions"))
            assert sec_res.status_code == 200, sec_res.get_data(as_text=True)
            patch.setattr(
                condition_module,
                "production_conditions",
                lambda *_, **__: pytest.fail("CSV configurations export must not project production conditions"),
            )
            patch.setattr(
                condition_module,
                "_calendar",
                lambda *_, **__: pytest.fail("CSV configurations export must not project calendar conditions"),
            )
            cfg_res = client.get(BASE + "/export", query_string=dict(export_query, format="csv", section="configurations"))
            assert cfg_res.status_code == 200, cfg_res.get_data(as_text=True)
        csv_rows = list(csv.reader(io.StringIO(csv_response.data.decode("utf-8-sig"))))
        header, exported = csv_rows[0], csv_rows[1:]
        assert len(header) == len(set(header)) and len(exported) > 51 * 3
        assert int(csv_response.headers["X-Workbench-Row-Count"]) == len(exported)
        assert csv_response.headers["X-Workbench-Export-Version"] == "2"
        csv_references = exported_history_references(header, exported)
        xlsx_response = client.get(BASE + "/export", query_string=dict(export_query, format="xlsx", section="all"))
        assert xlsx_response.status_code == 200, xlsx_response.get_data(as_text=True)
        workbook = load_workbook(io.BytesIO(xlsx_response.data), read_only=True, data_only=True)
        try:
            native = list(workbook["历史条目"].iter_rows(max_col=len(header), values_only=True))
            assert tuple(header) == native[0] and len(native) == 1 + len(exported)
            assert len(set(native[0])) == len(native[0])
            assert xlsx_response.headers["X-Workbench-Export-Version"] == "2"
            native_references = exported_history_references(header, native[1:])
            assert native_references == csv_references
            primary_count = len(native) - 1 + sum(sum(1 for _row in workbook[title].values) - 1
                                                for title in ("生产条件", "算法配置"))
            assert int(xlsx_response.headers["X-Workbench-Row-Count"]) == primary_count
            for value in (0,):
                assert any(type(cell) in (int, float) and cell == value for row in native[1:] for cell in row)
            assert any(type(cell) is float and cell > 0 for row in native[1:] for cell in row)
            assert any(cell is None for row in native[1:] for cell in row)
            entry_index, key_index = header.index("历史条目编号"), header.index("指标键")
            record_index = header.index("记录类型")
            csv_by_key = {(row[entry_index], row[key_index]): row for row in exported if row[record_index] == "指标值"}
            native_by_key = {(row[entry_index], row[key_index]): row for row in native[1:] if row[record_index] == "指标值"}
            assert set(csv_by_key) == set(native_by_key) == {(ref, key) for ref in expected for key in query["metric_keys"]}
            full_entries = {
                row["entry_ref"]: row
                for row in history_queries.read_history_all(
                    case.conn, query, section="entries", bind_snapshot=lambda scope, state: scope
                )[0]["entries"]
            }
            expected_units = {
                "overdue_count": "batch",
                "makespan_hours": "record",
                "machine_utilization_ratio": "machine",
            }
            for ref, entry in entries.items():
                full_entry = full_entries[ref]
                quantity = entry["scope"]["batch_quantity"]
                full_quantity = full_entry["scope"]["batch_quantity"]
                assert "batch_refs" not in entry["scope"] and "operation_refs" not in entry["scope"]
                assert "covered_batch_refs" not in quantity and quantity["member_unit"] == "batch"
                assert set(entry["reading_context"]["resource_window"]["cohort"]) == {"machine_count", "operator_count"}
                for path, value in (("scope.batch_quantity.covered_batch_refs", full_quantity["covered_batch_refs"]),
                                    ("scope.batch_refs", full_entry["scope"]["batch_refs"]),
                                    ("scope.operation_refs", full_entry["scope"]["operation_refs"]),
                                    ("reading_context.resource_window.cohort.machine_refs", full_entry["reading_context"]["resource_window"]["cohort"]["machine_refs"]),
                                    ("reading_context.resource_window.cohort.operator_refs", full_entry["reading_context"]["resource_window"]["cohort"]["operator_refs"])):
                    assert csv_references[ref, None, path] == value
                for key in query["metric_keys"]:
                    source_metric = entry["metrics"][key]
                    full_metric = full_entry["metrics"][key]
                    assert source_metric["member_unit"] == expected_units[key]
                    assert not {"covered_batch_refs", "covered_operation_refs", "covered_resource_refs"}.intersection(source_metric)
                    csv_row, native_row = csv_by_key[ref, key], native_by_key[ref, key]
                    for label, value in (("条目名称", entry["label"]), ("运行编号", entry["identity"]["run_ref"]), ("候选编号", entry["identity"]["candidate_ref"]),
                                         ("指标版本", source_metric["metric_version"]), ("指标范围", source_metric["scope"]),
                                         ("指标来源编号", source_metric["source"]["ref"]),
                                         ("批次总量单位", quantity["unit"]), ("批次总量覆盖状态", quantity["state"]),
                                         ("批次总量指标范围", quantity["scope"]), ("批次总量指标版本", quantity["metric_version"]),
                                         ("批次总量来源类型", quantity["source"]["kind"]), ("批次总量来源编号", quantity["source"]["ref"]),
                                         ("批次总量来源字段", quantity["source"]["path"])):
                        assert csv_row[header.index(label)] == native_row[header.index(label)] == value
                    for label, field in (("批次总量", "value"), ("批次总量已知小计", "known_subtotal"),
                                         ("批次总量已知批次数", "known_count"), ("批次总量未知批次数", "unknown_count"),
                                         ("批次总量总批次数", "total_count")):
                        number = native_row[header.index(label)]
                        assert type(number) in (int, float) and number == quantity[field]
                        assert float(csv_row[header.index(label)]) == quantity[field]
                    assert native_row[header.index("导出格式版本")] == 2
                    assert csv_row[header.index("导出格式版本")] == "2"
                    for field in (
                        "covered_batch_refs",
                        "covered_operation_refs",
                        "covered_resource_refs",
                        "closed_out_batch_refs",
                    ):
                        assert csv_references[ref, key, field] == full_metric[field]
                    for label in ("批次总量缺项编码", "批次总量缺项说明"):
                        assert native_row[header.index(label)] is None and csv_row[header.index(label)] == ""
                    value = source_metric["value"]
                    displayed = value * 100 if value is not None and source_metric["unit"] == "%" else value
                    number = native_row[header.index("数值")]
                    if displayed is None:
                        assert number is None and csv_row[header.index("数值")] == ""
                    else:
                        assert type(number) in (int, float) and number == pytest.approx(displayed)
                        assert float(csv_row[header.index("数值")]) == pytest.approx(displayed)
        finally:
            workbook.close()
    clone_run(case, "2026-09-13T09:00:00")
    from core.services.workbench.history.reading import HistoryReader

    with pytest.MonkeyPatch.context() as stale_patch:
        stale_patch.setattr(
            HistoryReader,
            "read",
            lambda *_, **__: pytest.fail("Stale history snapshot must reject before restoring full archives"),
        )
        stale_patch.setattr(
            HistoryReader,
            "metric_packet",
            lambda *_, **__: pytest.fail("Stale history snapshot must reject before projecting entry metrics"),
        )
        stale_list = client.get(BASE, query_string=dict(export_query))
        assert stale_list.status_code == 409 and stale_list.get_json()["error"]["code"] == "snapshot_stale"
        stale = client.get(BASE + "/export", query_string=dict(export_query, format="csv", section="entries"))
        assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"

    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history.projection import configuration_pair
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context

    with candidate_read_snapshot(case.conn):
        reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(case.conn, admit_history_query({}, strict_json=True)[0], expected[:2])
        selected_desc, reference_desc = anchors[expected[0]], anchors[expected[1]]
        selected_packet = reader.read(selected_desc)
        reference_packet = reader.read(reference_desc)
        configurations, objective = configuration_pair(reader, reference_desc, selected_desc)
        # 配置对照两侧各取自己那次运行保存的业务选择：目标清单与主目标的评分字段顺序。
        [targets] = [row for row in configurations["rows"] if row["field"] == "target_objectives"]
        for side, packet in (("before", reference_packet), ("after", selected_packet)):
            selection = packet.receipt.selection
            primary = selection["primary_objective"]
            assert targets[side]["value"] == selection["target_objectives"]
            assert objective[side]["value"] == {
                "name": primary, "field_order": selection["objective_field_order"][primary]}


def test_light_run_metric_reads_batch_quantity_from_the_admitted_scope(history_case):
    """候选指标的轻量读取从受理范围拿批次件数：取受理时保存的数量，现场改数量后不变。"""
    import json

    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.decision_read_models import decode_model
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.history_entries.packets import LightRunPacket
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case, run_ref = history_case, history_case.history_refs["run_ref"]
    scope = decode_model(WorkbenchRunRepository(case.conn).decision_read_model(run_ref, ("scope",)), ("scope",))["scope"]
    archive = case.conn.execute("SELECT conditions_archive_json FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()[0]
    admitted = {row["batch_ref"]: row["quantity"] for row in scope["batches"]}
    assert admitted and all(type(value) is int and value > 0 for value in admitted.values())
    assert sorted(admitted) == sorted(json.loads(case.conn.execute(
        "SELECT normalized_input_json FROM WorkbenchRunJobs WHERE run_ref=?", (run_ref,)).fetchone()[0])["batch_refs"])
    case.conn.execute("UPDATE Batches SET quantity=quantity+5")
    case.conn.commit()
    entry_ref = "run:" + run_ref
    with candidate_read_snapshot(case.conn):
        _, _, anchors = read_history_snapshot_context(case.conn, admit_history_query({}, strict_json=True)[0], [entry_ref])
        packet = HistoryReader(case.conn, common_window=None).metric_packet(anchors[entry_ref])
    assert isinstance(packet, LightRunPacket)
    assert packet.admitted_batches == {row["batch_ref"]: row for row in scope["batches"]}
    # 受理范围里的数量就是存档批次行的数量。
    stored = json.loads(archive)
    columns = stored["columns"]["Batches"]
    by_id = {row[columns.index("batch_id")]: row[columns.index("quantity")] for row in stored["tables"]["Batches"]}
    assert {row["batch_ref"]: by_id[row["batch_id"]] for row in scope["batches"]} == admitted
    client = api(history_case)
    with retained(case.conn):
        entries = read(client, timeline="run", state="complete", metric_keys=["overdue_count"])["data"]["entries"]
    quantity = next(row for row in entries if row["identity"]["run_ref"] == run_ref)["scope"]["batch_quantity"]
    assert quantity["value"] == sum(admitted.values()) and quantity["unknown_count"] == 0


def test_history_conditions_detect_outside_closed_out_actual_occupancy_change(candidate_case):
    """范围外已结案批次的报工完工时刻更正后，历史条件对照与同条件趋势均准确识别为 different。"""
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    case.batch("B2", due_date="2026-09-09")
    op_b = case.operation("B2", machine_id="M1", operator_id="O1")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()

    adopter = service(case.conn)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    store = CandidateStore(case.conn)

    def run_and_get(key, *batches, start_date="2026-09-09"):
        accepted = case.accept(key=key, settings=case.settings(*batches, start_date=start_date))
        return worker.execute(accepted["run_ref"], admit_claim=nullcontext(True))

    r_v1 = run_and_get("hist-outside-run-v1", "B1", "B2", start_date="2026-09-09")
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "hist-outside-adopt-v1", INTENT)["data"]["official_plan"]

    saved_report = case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0))["data"]["rows"][0]

    # 1. B1 在 v1 内报齐 08:00-10:00；第一次排 B2（09-09）：范围外已完工 B1 占 08:00-10:00，B2 排到 10:00。
    run_before = run_and_get("hist-outside-run-before", "B2", start_date="2026-09-09")
    with store.snapshot():
        task_before = next(row for row in store.tasks(run_before["candidates"][0]["candidate_ref"]) if row["op_id"] == op_b)
    assert task_before["start_time"] == datetime(2026, 9, 9, 10, 0)

    # 更正 B1 报工完工时刻为 12:00 后再次排 B2（其余条件完全不变）：B2 被推迟到 12:00。
    case.command("correct", saved_report["report_ref"], {"original_revision_ref": saved_report["revision_ref"],
                 "actual_end": "2026-09-09T12:00:00", "effective_processing_hours": 4.0, "reason": "核对完工时间"})
    run_after = run_and_get("hist-outside-run-after", "B2", start_date="2026-09-09")
    with store.snapshot():
        task_after = next(row for row in store.tasks(run_after["candidates"][0]["candidate_ref"]) if row["op_id"] == op_b)
    assert task_after["start_time"] == datetime(2026, 9, 9, 12, 0)

    client = api(case)
    ref_after = "run:" + run_after["run_ref"]
    compared = read(client, comparison="same_conditions", reference_run_ref=run_before["run_ref"],
                    selected_entry_ref=ref_after, metric_keys=["makespan_hours"])["data"]
    assert compared["comparison"]["conditions"]["state"] == "different"
    exec_cat = next(cat for cat in compared["comparison"]["conditions"]["categories"] if cat["key"] == "execution_baseline")
    assert exec_cat["state"] == "different"
    assert any(
        row["category"] == "execution_baseline"
        and row["field"] == "actual_end"
        and row["before"]["value"] == "2026-09-09T10:00:00"
        and row["after"]["value"] == "2026-09-09T12:00:00"
        for row in compared["comparison"]["conditions"]["rows"]
    )
    points_by_ref = {pt["entry_ref"]: pt for pt in compared["trend"]["points"]}
    assert points_by_ref[ref_after]["condition_state"] == "different"

    # 2. v2 起日 09-10 仅含 B2，B1 已结案退出 v2；再回拨 09-09 排 B2，退出正式计划的 B1 仍完整归档并参与历史条件投影。
    r_v2 = run_and_get("hist-outside-run-v2", "B2", start_date="2026-09-10")
    cand_v2 = r_v2["candidates"][0]["candidate_ref"]
    prev_v2 = adopter.preview(cand_v2)
    assert prev_v2["validation"]["can_adopt"] is True, prev_v2
    adopter.adopt(cand_v2, prev_v2["write_context"]["write_token"], "hist-outside-adopt-v2", INTENT)

    run_exited = run_and_get("hist-outside-run-exited", "B2", start_date="2026-09-09")
    reopt_exited = next(
        row["candidate_ref"]
        for row in run_exited["candidates"]
        if row["strategy_role"] == "global_reoptimize"
    )
    with store.snapshot():
        task_exited = next(row for row in store.tasks(reopt_exited) if row["op_id"] == op_b)
    assert task_exited["start_time"] == datetime(2026, 9, 9, 12, 0)
    all_rows = []
    for page in (1, 2):
        exited_compared = read(
            client,
            comparison="same_conditions",
            reference_run_ref=run_before["run_ref"],
            selected_entry_ref="run:" + run_exited["run_ref"],
            metric_keys=["makespan_hours"],
            condition_page=page,
            condition_size=50,
        )["data"]
        page_rows = exited_compared["comparison"]["conditions"]["rows"]
        all_rows.extend(page_rows)
        if len(page_rows) < 50:
            break
    exec_end_rows = [
        row
        for row in all_rows
        if row["category"] == "execution_baseline" and row["field"] == "actual_end"
    ]
    assert any(row["before"]["value"] == "2026-09-09T10:00:00" for row in exec_end_rows)
    assert any(row["after"]["value"] == "2026-09-09T12:00:00" for row in exec_end_rows)


def _run_batches(case, key, *batches, **settings):
    from core.services.workbench.run.worker import WorkbenchRunWorker

    accepted = case.accept(key=key, settings=case.settings(*batches, **settings))
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed["state"] == "complete", executed
    return executed


def test_rebuilt_material_requirement_keeps_its_business_identity_across_runs(candidate_case):
    """两次真实排产之间经批次公开接口删除无阶段、无到货的物料需求，再按原值重建（需求自增主键变化）：需求按批次 × 物料 ×
    用料位置成对，历史对照、同条件趋势与 CSV、XLSX「生产条件」都没有假差异。"""
    from tests.workbench.batch_support import batch_route_client, detail, post

    case = candidate_case
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b1_ref, material_ref = case.ref("batch", "B1"), case.ref("material", "STEEL")
    batches = batch_route_client(case.conn)
    requirement = {"row_key": None, "material_ref": material_ref, "required_quantity": 3, "available_quantity": 3,
                   "operation_ref": None, "arrivals": []}

    def save(payload, key):
        response = post(batches, "materials_update", payload, key=key, ref=b1_ref)
        assert response.status_code == 200, response.get_json()

    def requirement_ids():
        return [row[0] for row in case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B1'")]

    save({"removed_keys": [], "rows": [requirement]}, "history-material-add-0001")
    original_ids = requirement_ids()
    run_before = _run_batches(case, "history-material-run-before", "B1")["run_ref"]
    [row_key] = [row["row_key"] for row in detail(batches, b1_ref)["data"]["materials"]["requirements"]]
    save({"removed_keys": [row_key], "rows": []}, "history-material-remove-0001")
    save({"removed_keys": [], "rows": [requirement]}, "history-material-rebuild-0001")
    assert len(original_ids) == 1 and requirement_ids() != original_ids
    run_after = _run_batches(case, "history-material-run-after", "B1")["run_ref"]

    client = api(case)
    query = {"timeline": "run", "comparison": "same_conditions", "reference_run_ref": run_before,
             "selected_entry_ref": "run:" + run_after, "metric_keys": ["makespan_hours"]}
    doc, rows = _read_all_conditions(client, **query)
    assert doc["data"]["comparison"]["conditions"]["summary"]["different"] == 0, [row for row in rows if row["state"] == "different"]
    materials = [row for row in rows if row["category"] == "materials_outsource" and row["entity"]["key"].startswith(b1_ref + ":")]
    assert {row["entity"]["key"] for row in materials} == {b1_ref + ":material:" + material_ref + ":stage:before_start"}
    assert len(materials) == 7 and all(row["state"] == "equal" for row in materials)
    assert {row["before"]["value"] for row in materials if row["field"] == "use_operation_ref"} == {None}
    points = {point["entry_ref"]: point for point in doc["data"]["trend"]["points"]}
    assert points["run:" + run_after]["condition_state"] == "equal"

    snapshot = doc["meta"]["snapshot_ref"]
    _response, headers, csv_rows = _export_condition_csv_rows(client, snapshot, **query)
    assert csv_rows and all(row[headers.index("对照状态")] != "different" for row in csv_rows)
    xlsx = client.get(BASE + "/export", query_string={**query, "metric_keys": "makespan_hours", "snapshot_ref": snapshot,
                                                      "format": "xlsx", "section": "conditions"})
    assert xlsx.status_code == 200, xlsx.get_data(as_text=True)
    workbook = load_workbook(io.BytesIO(xlsx.data), read_only=True, data_only=True)
    try:
        sheet = list(workbook["生产条件"].iter_rows(values_only=True))
    finally:
        workbook.close()
    assert len(sheet) == len(csv_rows) + 1 and all(row[sheet[0].index("对照状态")] != "different" for row in sheet[1:])


def test_backfilled_earlier_report_adds_only_its_own_rows_across_runs(candidate_case):
    """同一道正式任务先报 11:00–12:00 一件，排产后经现场公开接口补报更早的 09:00–10:00 一件再排产：报工先按物理值一一
    抵消，原段六个字段相同，只多出补报的一段，补录不挤移原段的对照位置。真实更正一条闭合报工的工时、撤销一条后在同一开工
    时刻按另一工时重登，都只差这一格；点工序同一时点两条相同的零时长记录撤销一条，重数各算一条。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.field_workspace_support import FieldAPI
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    case.batch("B2")  # 只有一道真零工时点工序：同一时点登记两条相同的零时长报工核对重数。
    point_op = case.operation("B2", setup_us=0, unit_us=0)
    case.conn.commit()
    candidate_ref = _run_batches(case, "history-backfill-run-v1", "B1", "B2")["candidates"][0]["candidate_ref"]
    adopter = service(case.conn)
    version = adopter.adopt(candidate_ref, adopter.preview(candidate_ref)["write_context"]["write_token"],
                            "history-backfill-adopt-v1", INTENT)["data"]["official_plan"]["version"]
    field = FieldAPI(case)
    report = field.create(case.values(1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T12:00:00",
                                      effective_processing_hours=1.0))["data"]["rows"][0]
    op_ref = operation_ref(case, case.op_id)
    # 在制工序要有未过期的预计完工才能排产（受理预检的现场时刻是 2026-09-10 12:00）。
    estimated = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 12)).set_finish_estimate(
        op_ref, {"estimated_finish_at": "2026-09-11T16:00:00", "declared_operator": "调度员"}, request_key="history-backfill-eta-0001")
    assert estimated["result"] == "committed", estimated
    run_before = _run_batches(case, "history-backfill-run-before", "B1")["run_ref"]
    backfill = {"actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T10:00:00"}
    backfilled = field.create(case.values(1, effective_processing_hours=1.0, **backfill))["data"]["rows"][0]
    run_after = _run_batches(case, "history-backfill-run-after", "B1")["run_ref"]
    # 再独立更正一条真实闭合报工的有效工时；再撤销补报那条、在同一开工时刻按另一工时重登（报工号变了）；点工序在同一时点
    # 登记两条相同的合法零时长 0 件记录再报齐 3 件，排产后撤销其中一条再排产。
    case.command("correct", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "effective_processing_hours": 0.5, "reason": "核对工时"})
    run_corrected = _run_batches(case, "history-backfill-run-corrected", "B1")["run_ref"]
    case.command("report_void", backfilled["report_ref"], {"original_revision_ref": backfilled["revision_ref"],
                                                          "reason": "工时记错", "declared_operator": "班长"})
    field.create(case.values(1, effective_processing_hours=0.8, **backfill))
    run_recreated = _run_batches(case, "history-backfill-run-recreated", "B1")["run_ref"]
    point = {"actual_start": "2026-09-09T13:00:00", "actual_end": "2026-09-09T13:00:00", "effective_processing_hours": 0}
    points = [case.command("create", case.task(version, point_op), case.values(quantity, **point))["data"]["rows"][0]
              for quantity in (0, 0, 3)]
    run_points = _run_batches(case, "history-backfill-run-points", "B1", "B2")["run_ref"]
    case.command("report_void", points[0]["report_ref"], {"original_revision_ref": points[0]["revision_ref"],
                                                          "reason": "重复的空记录", "declared_operator": "班长"})
    run_point = _run_batches(case, "history-backfill-run-point", "B1", "B2")["run_ref"]

    client = api(case)
    rows, corrected, recreated, voided = (
        _read_all_conditions(client, timeline="run", comparison="same_conditions", reference_run_ref=before,
                             selected_entry_ref="run:" + after, metric_keys=["makespan_hours"])[1]
        for before, after in ((run_before, run_after), (run_after, run_corrected), (run_corrected, run_recreated),
                              (run_points, run_point)))
    reports = [row for row in rows if row["category"] == "execution_baseline" and row["entity"]["key"].startswith(op_ref + ":reports:")]
    kept = {row["field"]: row for row in reports if row["state"] == "equal"}
    added = {row["field"]: row for row in reports if row["state"] == "different"}
    assert len(reports) == 12 and len(kept) == len(added) == 6
    assert kept["actual_start"]["before"]["value"] == kept["actual_start"]["after"]["value"] == "2026-09-09T11:00:00"
    assert all(row["before"]["present"] is False and row["after"]["present"] is True for row in added.values())
    assert (added["actual_start"]["after"]["value"], added["actual_end"]["after"]["value"]) == ("2026-09-09T09:00:00", "2026-09-09T10:00:00")
    # 更正按报工成对，只差这一格，两侧都指向这条报工自己的位置（归档按工序永久编号、报工登记先后排列）。相同物理值按
    # 重数各算一条，只少一条空记录自己的六格；两条相同的空记录哪条算作少掉的都一样。
    [hours], [rerecorded], removed = ([row for row in compared if row["state"] == "different"]
                                      for compared in (corrected, recreated, voided))
    point_ref = operation_ref(case, point_op)
    operations = sorted([op_ref, point_ref])
    position = "capture.execution[{}].reports[{}].".format
    assert (hours["field"], hours["before"]["value"], hours["after"]["value"]) == ("effective_processing_hours", 1.0, 0.5)
    assert hours["before"]["source"]["path"] == hours["after"]["source"]["path"] == (
        position(operations.index(op_ref), 0) + "effective_processing_hours")
    # 撤销后重登的报工号不同，按两侧唯一的同一开工时刻成对：只差工时这一格，不是删六格再加六格。
    assert (rerecorded["field"], rerecorded["before"]["value"], rerecorded["after"]["value"]) == ("effective_processing_hours", 1.0, 0.8)
    assert rerecorded["entity"]["key"] == op_ref + ":reports:2026-09-09T09:00:00:0"
    assert len(removed) == 6 and all(row["before"]["present"] is True and row["after"]["present"] is False for row in removed)
    [prefix] = {row["before"]["source"]["path"][:-len(row["field"])] for row in removed}
    assert prefix in {position(operations.index(point_ref), index) for index in (0, 1)}


def test_material_requirements_on_two_out_of_scope_stages_keep_their_own_keys():
    """同一批同一物料绑在两道比较范围外的阶段工序上：各按真实绑定工序的永久编号成键，不挤成一个未知键；重建后自增主键与
    行序都变，仍逐条对上，只有真实改动的那条报变化。"""
    from core.services.workbench.history_entries.conditions import _compare, _materials, _Projection

    batch_ref, material_ref, first_op, second_op = "c" * 48, "a" * 48, "d" * 48, "e" * 48

    def requirements(*rows):
        projection = _Projection(SimpleNamespace(
            table={"BatchMaterials": [{"id": key, "batch_id": "B0", "material_id": "M0", "required_qty": qty, "available_qty": 0,
                                       "ready_status": "no", "reviewed_batch_quantity": 3, "quantity_review_required": 0}
                                      for key, _op, qty in rows],
                   "BatchMaterialStages": [{"requirement_id": key, "operation_id": op} for key, op, _qty in rows],
                   "BatchMaterialArrivals": [], "Suppliers": []}.__getitem__,
            original_table=lambda name: [], entity_refs={("material", "M0"): material_ref, ("batch", "B0"): batch_ref},
            operation_refs_by_id={11: first_op, 12: second_op},
            source=lambda path, origin="environment": {"kind": "run", "ref": "r" * 48, "path": path}))
        _materials(projection, {batch_ref: {"batch_id": "B0"}}, {})
        return projection

    categories = (("materials_outsource", "物料与外协"),)
    original = requirements((1, 11, 5), (2, 12, 7))
    keys = {key[1] for key in original.rows if key[2] == "required_qty"}
    prefix = batch_ref + ":material:" + material_ref + ":stage:"
    assert keys == {prefix + first_op, prefix + second_op}
    rebuilt = _compare(original, requirements((3, 12, 7), (4, 11, 5)), categories)
    assert rebuilt["summary"]["different"] == 0
    assert {row["state"] for row in rebuilt["rows"] if row["field"] == "use_operation_ref"} == {"unknown"}
    changed = _compare(original, requirements((3, 12, 7), (4, 11, 6)), categories)
    [quantity] = [row for row in changed["rows"] if row["state"] == "different"]
    assert (quantity["entity"]["key"], quantity["field"], quantity["before"]["value"], quantity["after"]["value"]) == (
        prefix + first_op, "required_qty", 5, 6)


def test_trial_adoption_with_outside_zero_hour_point_event_matches_candidate_conditions(trial_case, monkeypatch):
    """范围外存在真零工时已完工点事件时，候选与其试调采用归档一致，历史条件与静态指纹均判定一致；同一历史请求里候选运行
    与由它建稿的试调方案共用请求级 ``CandidateStore``，这次运行的归档只读一次、只准入成一份内存归档。"""
    from core.services.workbench.facts.candidate_facts import GenerationFacts
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.conn.execute(
        "UPDATE BatchOperations SET setup_us=0, unit_us=0, machine_id='M1', operator_id='O1' WHERE id=?",
        (case.op_id,),
    )
    case.batch("B2")
    case.operation("B2", machine_id="M1", operator_id="O1", unit_us=3_600_000_000)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = service(case.conn)

    # 1. 发布 v1（含 B1 真零工时点工序与 B2），对 B1 登记 2026-09-09T10:00:00 零时长完工点报工。
    r_v1 = worker.execute(case.accept(key="hist-point-v1-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "hist-point-adopt-v1", INTENT)["data"]["official_plan"]
    case.command("create", case.task(v1["version"], case.op_id), case.values(
        3, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=0.0))

    # 2. 发布 v2（起日 09-10 仅排 B2），让 09-09 10:00 完工的 B1 合法结案退出当前正式计划。
    r_v2 = worker.execute(case.accept(key="hist-point-v2-0002", settings=case.settings("B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True))
    cand_v2 = r_v2["candidates"][0]["candidate_ref"]
    prev_v2 = adopter.preview(cand_v2)
    assert prev_v2["validation"]["can_adopt"] is True, prev_v2
    adopter.adopt(cand_v2, prev_v2["write_context"]["write_token"], "hist-point-adopt-v2", INTENT)

    # 3. 起日 09-09 仅选 B2 生成候选（B1 为范围外真零工时完工点事件且在 09-09T00:00 之后），再由该候选建试调保存并正式采用。
    r_cand = worker.execute(case.accept(key="hist-point-b2-run-01", settings=case.settings("B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_ref = r_cand["candidates"][0]["candidate_ref"]
    saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="outside-point")
    t_adopter = trial_adopter(case.conn)
    t_prev = t_adopter.preview(saved["scenario_ref"])
    assert t_prev["validation"]["can_adopt"] is True, t_prev
    adopted = t_adopter.adopt(saved["scenario_ref"], t_prev["write_context"]["write_token"], "hist-point-trial-adopt", INTENT)
    assert adopted["ok"], adopted

    # 4. 候选运行与该试调采用的静态条件指纹完全一致，历史条件对照与同条件趋势均判定为 equal。
    run_entry_ref = "run:" + r_cand["run_ref"]
    adoption_entry_ref = "adoption:" + adopted["receipt_ref"]
    digests = dict(
        case.conn.execute(
            "SELECT entry_ref, static_condition_digest FROM WorkbenchHistoryEntries WHERE entry_ref IN (?, ?)",
            (run_entry_ref, adoption_entry_ref),
        ).fetchall()
    )
    assert digests[run_entry_ref] is not None
    assert digests[adoption_entry_ref] == digests[run_entry_ref]

    client = api(case)
    captured_runs, admitted_runs = [], []
    job_capture, init_facts = WorkbenchRunCandidateRepository.job_capture, GenerationFacts.__init__

    def counting_job_capture(repo, run_ref):
        captured_runs.append(run_ref)
        return job_capture(repo, run_ref)

    def counting_init(facts, capture, **kwargs):
        init_facts(facts, capture, **kwargs)
        admitted_runs.append(capture["run_ref"])

    monkeypatch.setattr(WorkbenchRunCandidateRepository, "job_capture", counting_job_capture)
    monkeypatch.setattr(GenerationFacts, "__init__", counting_init)
    compared = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=r_cand["run_ref"],
        selected_entry_ref=adoption_entry_ref,
        metric_keys=["makespan_hours"],
    )["data"]
    assert compared["comparison"]["conditions"]["state"] == "equal"
    points_by_ref = {pt["entry_ref"]: pt for pt in compared["trend"]["points"]}
    assert points_by_ref[adoption_entry_ref]["condition_state"] == "equal"
    # 参考运行与试调方案的候选来源是同一次运行：请求里只读一次它的归档原件，只建一份 GenerationFacts（及其内存归档）。
    assert captured_runs.count(r_cand["run_ref"]) == 1, captured_runs
    assert admitted_runs.count(r_cand["run_ref"]) == 1, admitted_runs


def test_pre_window_actual_the_trial_changeover_scan_consults_is_a_condition_difference(trial_case):
    """先生成 B2 的 9/10 候选，再发布同机另一工种的 B1 并登记 9/9 实绩，由原候选建稿、保存、采用：试调换型扫描读到这段窗前
    实绩作前序（换型 1 次），候选没有。详情、同条件趋势与生产条件 CSV 同判 different，差异只有它，出处是报工原位置。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case  # B1 的唯一工序在 M1/O1 上做车削（T1），B2 在同机做钻削（T2）。
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.batch("B2")
    case.operation("B2", op_type_id="T2", op_type_name="Drilling", unit_us=3_600_000_000)
    case.conn.commit()
    worker, adopter = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST), service(case.conn)

    def candidate(key, batch, start_date):
        result = worker.execute(case.accept(key=key, settings=case.settings(batch, start_date=start_date))["run_ref"],
                                admit_claim=nullcontext(True))
        return result["run_ref"], result["candidates"][0]["candidate_ref"]

    run_ref, cand_ref = candidate("hist-pre-window-b2-01", "B2", "2026-09-10")
    _, first = candidate("hist-pre-window-v1-01", "B1", "2026-09-09")
    version = adopter.adopt(first, adopter.preview(first)["write_context"]["write_token"], "hist-pre-window-adopt-v1",
                            INTENT)["data"]["official_plan"]["version"]
    case.command("create", case.task(version, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=3.0))
    saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="pre-window")
    t_adopter = trial_adopter(case.conn)
    t_prev = t_adopter.preview(saved["scenario_ref"])
    assert t_prev["validation"]["can_adopt"] is True, t_prev
    adopted = t_adopter.adopt(saved["scenario_ref"], t_prev["write_context"]["write_token"], "hist-pre-window-adopt", INTENT)
    client = api(case)
    entry_ref, b1_ref = "adoption:" + adopted["receipt_ref"], operation_ref(case, case.op_id)
    query = {"timeline": "official", "comparison": "same_conditions", "reference_run_ref": run_ref,
             "selected_entry_ref": entry_ref, "metric_keys": ["type_changeover_count"]}
    doc, rows = _read_all_conditions(client, **query)
    data = doc["data"]
    assert data["comparison"]["conditions"]["state"] == "different"
    assert {point["entry_ref"]: point for point in data["trend"]["points"]}[entry_ref]["condition_state"] == "different"
    changeover = data["selection"]["entry"]["metrics"]["type_changeover_count"]
    assert (changeover["value"], changeover["source"]["path"]) == (1, "head.admission.execution")
    differing = {(row["entity"]["key"], row["field"]): row for row in rows if row["state"] != "equal"}
    entity = b1_ref + ":outside_actual:2026-09-09T08:00:00:0"
    assert set(differing) == {(entity, field) for field in ("actual_start", "actual_end", "actual_machine_ref", "actual_operator_ref")}
    end = differing[entity, "actual_end"]
    assert (end["before"]["present"], end["after"]["value"], end["after"]["source"]["path"]) == (
        False, "2026-09-09T11:00:00", "head.admission.execution." + b1_ref + ".reports[0].actual_end")
    _response, headers, csv_rows = _export_condition_csv_rows(client, doc["meta"]["snapshot_ref"], **query)
    exported = {(row[headers.index("实体编号")], row[headers.index("字段")]): row for row in csv_rows}
    assert {key for key, row in exported.items() if row[headers.index("对照状态")] == "different"} == set(differing)
    assert exported[entity, "actual_end"][headers.index("所选来源字段")] == end["after"]["source"]["path"]


def test_two_candidates_of_one_run_after_other_pre_window_actuals_keep_equal_conditions(candidate_case, monkeypatch):
    """同一次排产的两张候选把 B3 分别排在 M2、M1，各自接在本机 9/9 窗前完工的 B2、B1 那段之后（两批 9/10 报齐后结案退出
    正式计划，仍归档进这次运行）：比较取双方换型扫描咨询到的窗前实绩并集，运行条目与另一张候选采用条目的详情、同条件趋势
    与生产条件 CSV 同判 equal，两段窗前实绩两侧都在。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case  # M1、M2 都能车削（T1）与铣削（T2）：B1 铣削固定 M1，B2 车削固定 M2，B3 铣削排进 v2 时定在 M2。
    case.conn.executescript("""INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2'); INSERT INTO Operators(operator_id,name) VALUES ('O2','O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2'),('M2','T1'),('M2','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2'),('O2','T1'),('O2','T2');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2'),('O2','M1'),('O2','M2');""")
    case.conn.execute("UPDATE BatchOperations SET op_type_id='T2', op_type_name='Milling' WHERE id=?", (case.op_id,))
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    b3 = case.operation("B3", op_type_id="T2", op_type_name="Milling", machine_id="M2", operator_id="O2")
    case.conn.commit()
    case.config(auto_assign_enabled="yes")
    adopter = service(case.conn)

    def adopt(ref, key):
        return adopter.adopt(ref, adopter.preview(ref)["write_context"]["write_token"], key + "-adopt", INTENT)

    def first(key, start_date, *batches):
        return _run_batches(case, key, *batches, start_date=start_date)["candidates"][0]["candidate_ref"]

    version = adopt(first("hist-two-machines-v1", "2026-09-09", "B1", "B2"), "hist-two-machines-v1")["data"]["official_plan"]["version"]
    for op_id, machine, quantity, start, end in ((case.op_id, "M1", 2, "09T08", "09T10"), (b2, "M2", 2, "09T08", "09T10"),
                                                 (case.op_id, "M1", 1, "10T10", "10T11"), (b2, "M1", 1, "10T11", "10T12")):
        case.command("create", case.task(version, op_id), case.values(
            quantity, actual_start="2026-09-" + start + ":00:00", actual_end="2026-09-" + end + ":00:00",
            effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", machine),
            actual_operator_ref=case.ref("operator", "O1" if machine == "M1" else "O2")))
    adopt(first("hist-two-machines-v2", "2026-09-11", "B3"), "hist-two-machines-v2")
    # B3 改为自动选机后从 9/10 起只排它：原计划不动的推荐候选仍在 M2（前序 B2 车削），全厂重新统筹改到前序同为铣削的 M1。
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL, operator_id=NULL WHERE id=?", (b3,))
    case.conn.commit()
    run = _run_batches(case, "hist-two-machines-run", "B3", start_date="2026-09-10")
    selected = next(row["candidate_ref"] for row in run["candidates"] if row["selected"])
    other = next(row["candidate_ref"] for row in run["candidates"] if row["strategy_role"] == "global_reoptimize")
    store = CandidateStore(case.conn)
    with store.snapshot():
        assert [[task["machine_id"] for task in store.tasks(ref)] for ref in (selected, other)] == [["M2"], ["M1"]]
    entry_ref = "adoption:" + adopt(other, "hist-two-machines-c")["receipt_ref"]
    # 两条目都存在不防占的窗前段，默认七日摘要都不保存，趋势与详情同走并集完整投影。
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchHistoryEntries WHERE entry_ref IN (?,?) AND default_7d_calendar_digest "
                             "IS NULL", ("run:" + run["run_ref"], entry_ref)).fetchone()[0] == 2
    client = api(case)
    query = {"timeline": "official", "comparison": "same_conditions", "reference_run_ref": run["run_ref"],
             "selected_entry_ref": entry_ref, "metric_keys": ["type_changeover_count"]}
    doc, rows = _read_all_conditions(client, **query)
    assert doc["data"]["comparison"]["conditions"]["state"] == "equal", [row for row in rows if row["state"] != "equal"]
    assert {point["entry_ref"]: point for point in doc["data"]["trend"]["points"]}[entry_ref]["condition_state"] == "equal"
    pre_window = {operation_ref(case, op_id) + ":outside_actual:2026-09-09T08:00:00:0" for op_id in (case.op_id, b2)}
    outside = [row for row in rows if row["entity"]["key"] in pre_window]
    assert len(outside) == 8 and all(row["before"]["present"] and row["after"]["present"] for row in outside)
    _response, headers, csv_rows = _export_condition_csv_rows(client, doc["meta"]["snapshot_ref"], **query)
    assert len(csv_rows) == len(rows) and {row[headers.index("对照状态")] for row in csv_rows} == {"equal"}
    # 同一请求里运行一侧按它实际读到的咨询段分别记忆，不串用。
    refs = ("run:" + run["run_ref"], entry_ref)
    with TransactionManager(case.conn).transaction():
        reader = HistoryReader(case.conn, common_window=None)
        anchors = read_history_snapshot_context(case.conn, admit_history_query({}, strict_json=True)[0], list(refs))[2]
        run_packet, chosen = (reader.read(anchors[ref]) for ref in refs)
        window = reader.window_bounds(chosen, 7)
        for other in (run_packet, chosen):
            reader.materialize_condition_pair(run_packet, other, window)
    alone, paired = (reader.condition_pair(run_packet, other, window)[0] for other in (run_packet, chosen))
    group = ("execution_baseline", operation_ref(case, case.op_id) + ":outside_actual")
    assert (len(alone["conditions"].facts[group]), len(paired["conditions"].facts[group])) == (1, 2)
    # 条目摘要先判出窗口条件要随比较而定（有不防占的窗前段），默认窗口摘要不算、也不为它投影日历；静态摘要照常给出。
    from core.services.workbench.facts.archived_calendar import ArchivedCalendar
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests

    projected, project = [], ArchivedCalendar.project
    monkeypatch.setattr(ArchivedCalendar, "project",
                        lambda calendar, *args, **kwargs: projected.append(args) or project(calendar, *args, **kwargs))
    digests = [extract_entry_condition_digests(packet, window) for packet in (run_packet, chosen)]
    assert [(static is not None, calendar) for _objective, static, calendar in digests] == [(True, None), (True, None)]
    assert projected == []


def test_trial_adoption_with_selected_closed_out_batch_matches_candidate_conditions(trial_case):
    """同选排产起日前已结案的 B1 与活跃 B2 时，候选运行与原样转试调采用的条件摘要、静态指纹与完成度指标完全一致。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M1", operator_id="O1", unit_us=3_600_000_000)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = service(case.conn)

    # 1. 发布 v1（含 B1、B2），在 09-09 对 B1 完整报工完工。
    r_v1 = worker.execute(case.accept(key="hist-closeout-v1-01", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "hist-closeout-adopt-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )

    # 2. 起日 09-10 同选已结案 B1 与活跃 B2 生成候选，原样转试调保存并正式采用。
    r_cand = worker.execute(case.accept(key="hist-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"], admit_claim=nullcontext(True))
    cand_ref = r_cand["candidates"][0]["candidate_ref"]
    saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="selected-closeout")
    t_adopter = trial_adopter(case.conn)
    t_prev = t_adopter.preview(saved["scenario_ref"])
    assert t_prev["validation"]["can_adopt"] is True, t_prev
    adopted = t_adopter.adopt(saved["scenario_ref"], t_prev["write_context"]["write_token"], "hist-closeout-trial-adopt", INTENT)
    assert adopted["ok"], adopted

    # 3. 候选与该试调采用静态条件指纹一致，历史同条件对比判定 equal，且完成度指标一致。
    run_entry_ref = "run:" + r_cand["run_ref"]
    adoption_entry_ref = "adoption:" + adopted["receipt_ref"]
    digests = dict(
        case.conn.execute(
            "SELECT entry_ref, static_condition_digest FROM WorkbenchHistoryEntries WHERE entry_ref IN (?, ?)",
            (run_entry_ref, adoption_entry_ref),
        ).fetchall()
    )
    assert digests[run_entry_ref] is not None
    assert digests[adoption_entry_ref] == digests[run_entry_ref]

    client = api(case)
    compared = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=r_cand["run_ref"],
        selected_entry_ref=adoption_entry_ref,
        metric_keys=[
            "expected_operation_count",
            "scheduled_operation_count",
            "unplanned_operation_count",
            "deferred_operation_count",
        ],
    )["data"]
    assert compared["comparison"]["conditions"]["state"] == "equal", compared["comparison"]["conditions"]["rows"]
    points_by_ref = {pt["entry_ref"]: pt for pt in compared["trend"]["points"]}
    assert points_by_ref[adoption_entry_ref]["condition_state"] == "equal"
    selected_metrics = compared["selection"]["entry"]["metrics"]
    reference_metrics = compared["selection"]["reference"]["metrics"]
    expected_values = {
        "expected_operation_count": 1,
        "scheduled_operation_count": 1,
        "unplanned_operation_count": 0,
        "deferred_operation_count": 0,
    }
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.decision_metrics import metric_definitions
    from core.services.workbench.history.metric_gate import gate_history_metric
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context

    op_keys = list(expected_values)
    hist_query, _ = admit_history_query({"metric_keys": op_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(case.conn, hist_query, [run_entry_ref, adoption_entry_ref])
        for entry in (run_entry_ref, adoption_entry_ref):
            materialize_history_metrics(hist_reader, anchors[entry], hist_query)
    run_proj = project_history_metrics(hist_reader, anchors[run_entry_ref], hist_query)["metrics"]
    trial_proj = project_history_metrics(hist_reader, anchors[adoption_entry_ref], hist_query)["metrics"]
    for key, expected_value in expected_values.items():
        assert selected_metrics[key]["value"] == expected_value
        assert selected_metrics[key]["value"] == reference_metrics[key]["value"]
        assert selected_metrics[key]["scope"] == reference_metrics[key]["scope"] == "full_admission"
        delta = gate_history_metric(
            by_metric[key], run_proj[key], trial_proj[key], production_state="equal", objective_state="equal"
        )
        assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)

    # 4. 历史导出保留指标结案批次永久编号（closed_out_batch_refs）引用行。
    b1_batch_ref = case.ref("batch", "B1")
    export_metrics = ["overdue_count", "total_tardiness_hours", "makespan_hours"]
    snap_doc = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=r_cand["run_ref"],
        selected_entry_ref=adoption_entry_ref,
        metric_keys=export_metrics,
    )
    csv_resp = client.get(
        BASE + "/export",
        query_string={
            "timeline": "official",
            "comparison": "same_conditions",
            "reference_run_ref": r_cand["run_ref"],
            "selected_entry_ref": adoption_entry_ref,
            "metric_keys": ",".join(export_metrics),
            "snapshot_ref": snap_doc["meta"]["snapshot_ref"],
            "format": "csv",
            "section": "entries",
        },
    )
    assert csv_resp.status_code == 200, csv_resp.get_data(as_text=True)
    csv_rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
    header, body = csv_rows[0], csv_rows[1:]
    refs_map = exported_history_references(header, body)
    assert refs_map[adoption_entry_ref, "overdue_count", "closed_out_batch_refs"] == [b1_batch_ref]
    assert refs_map[adoption_entry_ref, "total_tardiness_hours", "closed_out_batch_refs"] == [b1_batch_ref]
    assert refs_map[adoption_entry_ref, "makespan_hours", "closed_out_batch_refs"] is None
    field_idx, label_idx, kind_idx = header.index("引用字段"), header.index("引用名称"), header.index("引用对象类型")
    closed_ref_rows = [row for row in body if row[field_idx] == "closed_out_batch_refs"]
    assert closed_ref_rows and all(row[label_idx] == "指标结案批次永久编号" and row[kind_idx] == "批次" for row in closed_ref_rows)


def test_failed_and_queued_run_history_reads_frozen_admission_counts_without_recomputing(candidate_case, monkeypatch):
    """无候选运行记录（queued / failed）的历史应排/待料数直接读冻结 decision_read_model，不重跑预检分类。"""
    from core.models.workbench_run_receipt import FailedReceipt
    from core.services.workbench.facts import preflight_checks
    from core.services.workbench.facts.candidate_facts import admit_generation_facts
    from core.services.workbench.facts.candidate_store import decode_capture_row
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.run.terminal import prepare_terminal_without_results, record_terminal_without_results
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.shared.refs import new_ref
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    # B1 在 09-09 整批完工结案；B2 有两道工序，其中 op2 缺料（stage 策略下待料暂缓）。
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2_ready = case.operation("B2", seq=1, unit_us=1_800_000_000, machine_id="M1", operator_id="O1")
    op_b2_wait = case.operation("B2", seq=2, unit_us=1_800_000_000, machine_id="M1", operator_id="O1")
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    adopter = service(case.conn)
    r_v1 = worker.execute(case.accept(key="hist-frozen-v1-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    v1_cand = r_v1["candidates"][0]["candidate_ref"]
    v1_prev = adopter.preview(v1_cand)
    assert v1_prev["validation"]["can_adopt"] is True, v1_prev
    v1 = adopter.adopt(v1_cand, v1_prev["write_context"]["write_token"], "hist-frozen-adopt-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT-STAGE','关键坯料','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B2','MAT-STAGE',2,0,'no',2,0)"
    ).lastrowid
    case.conn.execute("INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)", (req_id, op_b2_wait))
    case.conn.commit()

    stage_settings = case.settings("B1", "B2", start_date="2026-09-10", material_strategy="stage", ready_check=True)
    queued_ref = case.accept(key="hist-frozen-queued-01", settings=stage_settings)["run_ref"]
    failed_ref = case.accept(key="hist-frozen-failed-01", settings=stage_settings)["run_ref"]
    repo = WorkbenchRunRepository(case.conn)
    repo.claim(failed_ref, new_ref(), "2026-09-10T08:00:01")
    case.conn.commit()
    failed_row = repo.get(failed_ref)
    failure = FailedReceipt("failed", {"code": "fixture_failed", "message": "Simulated worker failure"}, None)
    capture = decode_capture_row(failed_ref, failed_row)
    record_terminal_without_results(case.conn, prepare_terminal_without_results(
        failed_row, capture, admit_generation_facts(capture), failure, "2026-09-10T08:00:02"
    ))
    case.conn.commit()

    # 确认两个运行都未产生候选，但冻结读模型已保存准确的 3 工序范围（1 结案、1 应排、1 待料）。
    monkeypatch.setattr(
        preflight_checks,
        "PreflightChecks",
        lambda *_, **__: pytest.fail("History metrics must read frozen decision_read_model instead of recomputing"),
    )
    monkeypatch.setattr(
        HistoryReader,
        "condition_source",
        lambda *_, **__: pytest.fail("History metrics for no-candidate runs must not build condition_source"),
    )
    client = api(case)
    assert op_b2_ready != op_b2_wait
    for state, run_ref in (("queued", queued_ref), ("failed", failed_ref)):
        entry_ref = "run:" + run_ref
        doc = read(
            client,
            timeline="run",
            state=state,
            selected_entry_ref=entry_ref,
            metric_keys=["expected_operation_count", "deferred_operation_count"],
        )
        entry = doc["data"]["selection"]["entry"]
        assert entry["scope"]["operation_count"] == 3
        expected_metric = entry["metrics"]["expected_operation_count"]
        deferred_metric = entry["metrics"]["deferred_operation_count"]
        assert expected_metric["value"] == 1 and expected_metric["total_count"] == 2 and expected_metric["state"] == "complete"
        assert deferred_metric["value"] == 1 and deferred_metric["total_count"] == 2 and deferred_metric["state"] == "complete"
        assert expected_metric["source"] == {"kind": "run", "ref": run_ref, "path": "decision_read_model.context"}
        assert deferred_metric["source"] == {"kind": "run", "ref": run_ref, "path": "decision_read_model.context"}
        csv_resp = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "state": state,
                "selected_entry_ref": entry_ref,
                "metric_keys": "expected_operation_count,deferred_operation_count",
                "snapshot_ref": doc["meta"]["snapshot_ref"],
                "format": "csv",
                "section": "entries",
            },
        )
        assert csv_resp.status_code == 200, csv_resp.get_data(as_text=True)
        csv_rows = list(csv.reader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
        header, body = csv_rows[0], csv_rows[1:]
        record_idx = header.index("记录类型")
        entry_idx = header.index("历史条目编号")
        key_idx = header.index("指标键")
        path_idx = header.index("指标来源字段")
        exported_paths = {
            row[key_idx]: row[path_idx]
            for row in body
            if row[record_idx] == "指标值" and row[entry_idx] == entry_ref
        }
        assert exported_paths == {
            "expected_operation_count": "decision_read_model.context",
            "deferred_operation_count": "decision_read_model.context",
        }


def test_history_saved_schedule_resource_coverage_includes_multi_segment_actuals_and_excludes_external_and_point(
    candidate_case,
):
    """历史资源覆盖集合复用 resource_cohort：包含多段报工跨机/跨人实占资源，排除外协与零时长点工序。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.run_decision_support import add_pair

    case = candidate_case
    day = "2026-09-09"
    # M2/O2 仅出现在 B1.op1 的第二段报工中；M3/O3 仅被零时长点工序选中；B2.op1 为外协。
    add_pair(case, "M2", "O2")
    add_pair(case, "M3", "O3")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','外协','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','外协厂1',86400000000)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('P1',1,'EXT','外协','external','S1',86400000000)"
    )
    case.conn.execute("UPDATE Batches SET quantity=3 WHERE batch_id='B1'")
    case.batch("B2", quantity=1)
    case.operation(
        "B2",
        seq=1,
        op_type_id="EXT",
        op_type_name="外协",
        source="external",
        supplier_id="S1",
        machine_id=None,
        operator_id=None,
        ext_us=86_400_000_000,
        setup_us=None,
        unit_us=None,
    )
    case.operation("B1", seq=3, machine_id="M1", operator_id="O1", setup_us=3_600_000_000, unit_us=0)
    case.conn.commit()

    first = case.accept(key="hist-res-cov-run-1", settings=case.settings("B1", "B2", start_date=day))
    first_res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        first["run_ref"], admit_claim=nullcontext(True)
    )
    assert first_res is not None and first_res["state"] == "complete", first_res
    version = service(case.conn).adopt(
        first_res["candidates"][0]["candidate_ref"],
        preview(case, first_res["candidates"][0]["candidate_ref"]),
        "hist-res-cov-adopt-1",
        INTENT,
    )["data"]["official_plan"]["version"]
    m1, m2, m3 = case.ref("machine", "M1"), case.ref("machine", "M2"), case.ref("machine", "M3")
    o1, o2, o3 = case.ref("operator", "O1"), case.ref("operator", "O2"), case.ref("operator", "O3")
    for qty, hour, machine, operator in ((1, 8, m1, o1), (2, 9, m2, o2)):
        outcome = case.command("create", case.task(version, case.op_id), case.values(
            qty,
            actual_start=f"{day}T{hour:02d}:00:00",
            actual_end=f"{day}T{hour + 1:02d}:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=machine,
            actual_operator_ref=operator,
        ))
        assert outcome["result"] == "committed", outcome

    # 第二轮排产再引入仅选 M3/O3 的零时长点工序，确认历史资源覆盖集合将其排除。
    case.operation("B1", seq=2, machine_id="M3", operator_id="O3", setup_us=0, unit_us=0)
    case.conn.commit()
    second = case.accept(
        key="hist-res-cov-run-2",
        settings=case.settings("B1", "B2", start_date=day, completed_policy="preserve_actuals"),
    )
    second_res = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        second["run_ref"], admit_claim=nullcontext(True)
    )
    assert second_res is not None and second_res["state"] == "complete", second_res
    run_ref = second_res["run_ref"]
    with TransactionManager(case.conn).transaction():
        hist_query, common_window = admit_history_query(
            {
                "metric_keys": ["machine_used_count", "operator_used_count"],
                "range_start": f"{day}T00:00:00",
                "range_end": "2026-09-11T00:00:00",
            },
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=common_window)
        _, _, anchors = read_history_snapshot_context(case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + run_ref])
        materialize_history_metrics(reader, anchors["run:" + run_ref], hist_query)
    projected = project_history_metrics(reader, anchors["run:" + run_ref], hist_query)
    assert projected["metrics"]["machine_used_count"]["covered_resource_refs"] == sorted([m1, m2])
    assert projected["metrics"]["operator_used_count"]["covered_resource_refs"] == sorted([o1, o2])
    assert m3 not in projected["metrics"]["machine_used_count"]["covered_resource_refs"]
    assert o3 not in projected["metrics"]["operator_used_count"]["covered_resource_refs"]

    # OD-21：按排产默认窗口查询，saved_schedule_resources 指标的覆盖集合同样含第二段报工的 M2/O2。
    import json

    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + run_ref])
        ctx = json.loads(
            case.conn.execute(
                "SELECT context_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
                (run_ref,),
            ).fetchone()[0]
        )
        default_query, default_window = admit_history_query(
            {
                "metric_keys": ["machine_used_count", "operator_used_count"],
                "range_start": ctx["range_start"],
                "range_end": ctx["range_end"],
            },
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=default_window)
    with TransactionManager(case.conn).transaction():
        materialize_history_metrics(reader, anchors["run:" + run_ref], default_query)
    default_projected = project_history_metrics(reader, anchors["run:" + run_ref], default_query)
    assert default_projected["metrics"]["machine_used_count"]["covered_resource_refs"] == sorted([m1, m2])
    assert default_projected["metrics"]["operator_used_count"]["covered_resource_refs"] == sorted([o1, o2])


def test_trial_adopted_unchanged_candidate_with_deferred_material_ops_compares_comparable_zero(candidate_case):
    """M7：含待料工序的候选原样转试调采用后，6 项工序计数指标统一为 full_admission、覆盖活跃工序、对比 comparable 且差值为 0。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_adoption_support import INTENT, saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = candidate_case
    case.batch("B2", quantity=2, due_date="2026-09-20")
    case.operation("B2", seq=1, unit_us=1_800_000_000, machine_id="M1", operator_id="O1")
    op_b2_wait = case.operation("B2", seq=2, unit_us=1_800_000_000, machine_id="M1", operator_id="O1")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT-M7','缺料钢材','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B2','MAT-M7',2,0,'no',2,0)"
    ).lastrowid
    case.conn.execute("INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)", (req_id, op_b2_wait))
    case.conn.commit()

    stage_settings = case.settings("B1", "B2", start_date="2026-09-10", material_strategy="stage", ready_check=True)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    r_cand = worker.execute(
        case.accept(key="hist-m7-deferred-run-01", settings=stage_settings)["run_ref"],
        admit_claim=nullcontext(True),
    )
    cand_ref = r_cand["candidates"][0]["candidate_ref"]
    saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="m7-deferred")
    adopter = trial_adopter(case.conn)
    prev = adopter.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is True, prev
    adopted = adopter.adopt(saved["scenario_ref"], prev["write_context"]["write_token"], "hist-m7-adopt-01", INTENT)
    assert adopted["ok"], adopted

    client = api(case)
    op_count_keys = [
        "expected_operation_count",
        "scheduled_operation_count",
        "unplanned_operation_count",
        "deferred_operation_count",
        "changed_operation_count",
        "machine_change_count",
    ]
    compared = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=r_cand["run_ref"],
        selected_entry_ref="adoption:" + adopted["receipt_ref"],
        metric_keys=op_count_keys,
    )["data"]
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.decision_metrics import metric_definitions
    from core.services.workbench.history.metric_gate import gate_history_metric
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context

    run_entry_ref = "run:" + r_cand["run_ref"]
    adoption_entry_ref = "adoption:" + adopted["receipt_ref"]
    hist_query, _ = admit_history_query({"metric_keys": op_count_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(case.conn, hist_query, [run_entry_ref, adoption_entry_ref])
        for entry in (run_entry_ref, adoption_entry_ref):
            materialize_history_metrics(hist_reader, anchors[entry], hist_query)
    run_proj = project_history_metrics(hist_reader, anchors[run_entry_ref], hist_query)["metrics"]
    trial_proj = project_history_metrics(hist_reader, anchors[adoption_entry_ref], hist_query)["metrics"]

    assert compared["comparison"]["conditions"]["state"] == "equal"
    selected_metrics = compared["selection"]["entry"]["metrics"]
    reference_metrics = compared["selection"]["reference"]["metrics"]
    assert selected_metrics["deferred_operation_count"]["value"] == 1
    assert selected_metrics["expected_operation_count"]["value"] == 2
    active_covered = run_proj["expected_operation_count"]["covered_operation_refs"]
    assert len(active_covered) == 3
    for key in op_count_keys[:4]:
        assert selected_metrics[key]["scope"] == reference_metrics[key]["scope"] == "full_admission"
        assert selected_metrics[key]["total_count"] == reference_metrics[key]["total_count"] == 3
        assert trial_proj[key]["covered_operation_refs"] == active_covered
        delta = gate_history_metric(
            by_metric[key], run_proj[key], trial_proj[key], production_state="equal", objective_state="equal"
        )
        assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)
    for key in op_count_keys[4:]:
        assert selected_metrics[key]["scope"] == "full_admission"
        assert selected_metrics[key]["total_count"] == 3
        assert trial_proj[key]["covered_operation_refs"] == active_covered


@pytest.mark.parametrize("use_recommended", [False, True])
def test_history_stability_metrics_compare_only_when_comparison_baseline_matches(candidate_case, use_recommended):
    """MAJOR 5 + M7：非推荐候选原样转试调采用后与运行条目对照时，前 4 项 comparable 差值 0、后 2 项稳定性指标因对照基准不同返 different_coverage；推荐候选原样转试调采用则 6 项全 comparable 且差值为 0；同目标双运行对照也经公开 comparison.metric_deltas 验证。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.facts.decision_metrics import metric_definitions
    from core.services.workbench.history.metric_gate import gate_history_metric
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_adoption_support import INTENT, saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = candidate_case
    run_ref, cand_refs = compute_two_objectives(case)
    run_ref_2 = (
        WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            case.accept(key="hist-major5-second-run-01", settings=case.settings("B1", "B2", "B3", "B4"))["run_ref"],
            admit_claim=nullcontext(True),
        )["run_ref"]
        if not use_recommended
        else None
    )
    client = api(case)
    op_count_keys = [
        "expected_operation_count",
        "scheduled_operation_count",
        "unplanned_operation_count",
        "deferred_operation_count",
        "changed_operation_count",
        "machine_change_count",
    ]
    run_entry = read(
        client,
        timeline="run",
        selected_entry_ref="run:" + run_ref,
        metric_keys=op_count_keys,
    )["data"]["selection"]["entry"]
    recommended_ref = run_entry["identity"]["candidate_ref"]
    (other_ref,) = [ref for ref in cand_refs if ref != recommended_ref]
    chosen_ref = recommended_ref if use_recommended else other_ref

    saved = saved_scenario(
        case,
        {"base": {"candidate_ref": chosen_ref}},
        changed=False,
        suffix="major5-rec" if use_recommended else "major5-other",
    )
    adopter = trial_adopter(case.conn)
    prev = adopter.preview(saved["scenario_ref"])
    assert prev["validation"]["can_adopt"] is True, prev
    adopted = adopter.adopt(
        saved["scenario_ref"],
        prev["write_context"]["write_token"],
        "hist-major5-rec-01" if use_recommended else "hist-major5-other-01",
        INTENT,
    )
    assert adopted["ok"], adopted
    run_entry_ref = "run:" + run_ref
    trial_entry_ref = "adoption:" + adopted["receipt_ref"]

    # 1. 公开 HTTP 读取校验：条件一致、公开暴露 comparison_baseline 永久引用；稳定性指标出处试调为持久批次影响账单、运行为候选对照行。
    compared = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=run_ref,
        selected_entry_ref=trial_entry_ref,
        metric_keys=op_count_keys,
    )["data"]
    assert compared["comparison"]["conditions"]["state"] == "equal"
    assert compared["comparison"]["objective"]["state"] == "unknown"
    # 试调没有自己评分的候选：评分依据路径为 None，present=False 记为未记录。
    trial_objective = compared["comparison"]["objective"]["after"]
    assert trial_objective["present"] is False and trial_objective["state"] == "unknown" and trial_objective["value"] is None
    assert trial_objective["source"] == {"kind": "trial", "ref": saved["scenario_ref"], "path": None}
    assert trial_objective["reason"]["code"] == "objective_basis_not_recorded"
    for key in op_count_keys[4:]:
        assert compared["selection"]["entry"]["metrics"][key]["comparison_baseline"] == "candidate:" + chosen_ref
        assert compared["selection"]["reference"]["metrics"][key]["comparison_baseline"] == "candidate:" + recommended_ref
        assert compared["selection"]["entry"]["metrics"][key]["source"]["path"] == "plan_impacts"
        assert compared["selection"]["reference"]["metrics"][key]["source"]["path"] == "WorkbenchRunSideOperations"
    for key in op_count_keys[:4]:
        assert "comparison_baseline" not in compared["selection"]["entry"]["metrics"][key]

    # 2. 门禁核对：非推荐候选试调前 4 项 comparable 差值 0、后 2 项因对照基准不同返 different_coverage；推荐候选试调 6 项全 comparable 差值 0。
    hist_query, _ = admit_history_query({"metric_keys": op_count_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(case.conn, hist_query, [run_entry_ref, trial_entry_ref])
        for entry in (run_entry_ref, trial_entry_ref):
            materialize_history_metrics(hist_reader, anchors[entry], hist_query)
    run_proj = project_history_metrics(hist_reader, anchors[run_entry_ref], hist_query)["metrics"]
    trial_proj = project_history_metrics(hist_reader, anchors[trial_entry_ref], hist_query)["metrics"]

    for key in op_count_keys[:4]:
        delta = gate_history_metric(
            by_metric[key], run_proj[key], trial_proj[key], production_state="equal", objective_state="equal"
        )
        assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)
    for key in op_count_keys[4:]:
        assert run_proj[key]["comparison_baseline"] == "candidate:" + recommended_ref
        assert trial_proj[key]["comparison_baseline"] == "candidate:" + chosen_ref
        delta = gate_history_metric(
            by_metric[key], run_proj[key], trial_proj[key], production_state="equal", objective_state="equal"
        )
        if use_recommended:
            assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)
        else:
            assert delta["state"] == "different_coverage" and delta["value"] is None, (key, delta)
            assert delta["reason"]["code"] == "history_stability_baseline_changed"

    # 3. 公开 trend.points[*].connections、导出对照基准列与同条件同目标 HTTP comparison.metric_deltas 端到端验证。
    if run_ref_2 is not None:
        observed_runs = read(client, timeline="run", comparison="observed", order="asc", metric_keys=op_count_keys)
        trend_points = observed_runs["data"]["trend"]["points"]
        assert len(trend_points) == 2
        for key in op_count_keys[:4]:
            assert trend_points[1]["connections"][key] is True, (key, trend_points[1]["connections"])
        for key in op_count_keys[4:]:
            b0 = trend_points[0]["metrics"][key]["comparison_baseline"]
            b1 = trend_points[1]["metrics"][key]["comparison_baseline"]
            assert b0 and b1 and b0 != b1
            assert trend_points[1]["connections"][key] is False, (key, b0, b1)

        csv_res = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "order": "asc",
                "metric_keys": ",".join(op_count_keys),
                "snapshot_ref": observed_runs["meta"]["snapshot_ref"],
                "format": "csv",
                "section": "entries",
            },
        )
        assert csv_res.status_code == 200, csv_res.get_data(as_text=True)
        csv_rows = list(csv.reader(io.StringIO(csv_res.data.decode("utf-8-sig"))))
        csv_header = csv_rows[0]
        assert "对照基准" in csv_header
        baseline_col = csv_header.index("对照基准")
        key_col, type_col, entry_col = csv_header.index("指标键"), csv_header.index("记录类型"), csv_header.index("历史条目编号")
        csv_baselines = {
            (row[entry_col], row[key_col]): row[baseline_col]
            for row in csv_rows[1:]
            if row[type_col] == "指标值"
        }
        for key in op_count_keys[:4]:
            assert csv_baselines[(run_entry_ref, key)] == ""
        for key in op_count_keys[4:]:
            assert csv_baselines[(run_entry_ref, key)] == "candidate:" + recommended_ref

        xlsx_res = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "order": "asc",
                "metric_keys": ",".join(op_count_keys),
                "snapshot_ref": observed_runs["meta"]["snapshot_ref"],
                "format": "xlsx",
                "section": "all",
            },
        )
        assert xlsx_res.status_code == 200, xlsx_res.get_data(as_text=True)
        workbook = load_workbook(io.BytesIO(xlsx_res.data), read_only=True, data_only=True)
        try:
            native = list(workbook["历史条目"].iter_rows(values_only=True))
            xlsx_header = native[0]
            assert "对照基准" in xlsx_header
            xb_col = xlsx_header.index("对照基准")
            xk_col, xt_col, xe_col = xlsx_header.index("指标键"), xlsx_header.index("记录类型"), xlsx_header.index("历史条目编号")
            xlsx_baselines = {(row[xe_col], row[xk_col]): row[xb_col] for row in native[1:] if row[xt_col] == "指标值"}
            for key in op_count_keys[:4]:
                assert xlsx_baselines[(run_entry_ref, key)] is None
            for key in op_count_keys[4:]:
                assert xlsx_baselines[(run_entry_ref, key)] == "candidate:" + recommended_ref
        finally:
            workbook.close()

        same_http = read(
            client,
            timeline="run",
            comparison="same_conditions",
            reference_run_ref=run_ref,
            selected_entry_ref=run_entry_ref,
            metric_keys=op_count_keys,
        )["data"]
        assert same_http["comparison"]["conditions"]["state"] == "equal"
        assert same_http["comparison"]["objective"]["state"] == "equal"
        for key in op_count_keys:
            delta = same_http["comparison"]["metric_deltas"][key]
            assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)

        diff_http = read(
            client,
            timeline="run",
            comparison="same_conditions",
            reference_run_ref=run_ref,
            selected_entry_ref="run:" + run_ref_2,
            metric_keys=op_count_keys,
        )["data"]
        assert diff_http["comparison"]["conditions"]["state"] == "equal"
        assert diff_http["comparison"]["objective"]["state"] == "equal"
        for key in op_count_keys[:4]:
            delta = diff_http["comparison"]["metric_deltas"][key]
            assert delta["state"] == "comparable" and delta["value"] == 0 and delta["direction"] == "equal", (key, delta)
        for key in op_count_keys[4:]:
            delta = diff_http["comparison"]["metric_deltas"][key]
            assert delta["state"] == "different_coverage" and delta["value"] is None, (key, delta)
            assert delta["reason"]["code"] == "history_stability_baseline_changed"


def test_equal_total_tardiness_split_differently_gates_history_comparison_exactly_equal(candidate_case):
    """同一次急件重排：运行条目是推荐的 B2→B1（拖期 8.4 + 32.8），原计划不动的 B1→B2（32.4 + 8.8）再正式采用成为采用
    条目。两条目生产条件与目标相同、总拖期都是 41.2 小时，同条件历史对照的总拖期差值严格为 0、方向为相同。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.test_run_decision_api import equal_tardiness_regrouped_run

    case = candidate_case
    run_ref, kept, rushed = equal_tardiness_regrouped_run(case)
    adopted = service(case.conn).adopt(kept, preview(case, kept), "equal-tardiness-official-v2", INTENT)
    client = api(case)
    data = read(client, timeline="official", comparison="same_conditions", reference_run_ref=run_ref,
                selected_entry_ref="adoption:" + adopted["receipt_ref"], metric_keys=["total_tardiness_hours"])["data"]
    reference, entry = data["selection"]["reference"], data["selection"]["entry"]
    assert (reference["identity"]["candidate_ref"], entry["identity"]["candidate_ref"]) == (rushed, kept)
    assert reference["metrics"]["total_tardiness_hours"]["value"] == entry["metrics"]["total_tardiness_hours"]["value"] == 41.2
    comparison = data["comparison"]
    assert (comparison["conditions"]["state"], comparison["objective"]["state"]) == ("equal", "equal")
    delta = comparison["metric_deltas"]["total_tardiness_hours"]
    assert (delta["state"], delta["direction"], delta["value"]) == ("comparable", "equal", 0.0)


def test_history_resource_window_rejects_noncanonical_subsecond_timestamps(history_case):
    """R6-MIN03：决策历史资源共同窗口与主决策窗口统一走 parse_local_time，拒绝 .1 与 .000000。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_decision_history import admit_history_query

    client = api(history_case)
    for bad_start, bad_end in (
        ("2026-09-09T08:00:00.1", "2026-09-09T16:00:00"),
        ("2026-09-09T08:00:00.000000", "2026-09-09T16:00:00"),
        ("2026-09-09T08:00:00", "2026-09-09T16:00:00.5"),
        ("2026-09-09T08:00:00", "2026-09-09T16:00:00.000000"),
        ("2026-09-09 08:00:00", "2026-09-09T16:00:00"),
    ):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            admit_history_query({"range_start": bad_start, "range_end": bad_end}, strict_json=False)
        assert (exc_info.value.code, exc_info.value.status) == ("invalid_input", 422)

        resp = client.get(BASE, query_string={"range_start": bad_start, "range_end": bad_end})
        assert resp.status_code == 422 and resp.get_json()["error"]["code"] == "invalid_input"

    admitted, window = admit_history_query(
        {"range_start": "2026-09-09T08:00:00.123456", "range_end": "2026-09-09T16:00:00", "page": "2"},
        strict_json=False,
    )
    assert window is not None and admitted["page"] == 2
    assert (admitted["range_start"], admitted["range_end"]) == (
        "2026-09-09T08:00:00.123456",
        "2026-09-09T16:00:00",
    )
    for key, str_val in (
        ("page", "2"),
        ("size", "20"),
        ("condition_page", "2"),
        ("condition_size", "20"),
        ("resource_window_days", "7"),
    ):
        with pytest.raises(WorkbenchCommandRejected) as strict_exc:
            admit_history_query({key: str_val}, strict_json=True)
        assert (strict_exc.value.code, strict_exc.value.status) == ("invalid_input", 422)

    # R4-MIN-3：strict_json=True 时严格区分“省略键”与“显式 None”：11 个非空字段显式 None 一律拒绝，7 个可空字段显式 None 保持接受。
    rejected_null_fields = (
        "page", "size", "condition_page", "condition_size", "resource_window_days", "metric_keys",
        "timeline", "comparison", "state", "sort", "order",
    )
    for key in rejected_null_fields:
        with pytest.raises(WorkbenchCommandRejected) as null_exc:
            admit_history_query({key: None}, strict_json=True)
        assert (null_exc.value.code, null_exc.value.status) == ("invalid_input", 422), key

    nullable_fields = (
        "date_from", "date_to", "range_start", "range_end",
        "reference_run_ref", "selected_entry_ref", "snapshot_ref",
    )
    for key in nullable_fields:
        accepted_null, _ = admit_history_query({key: None}, strict_json=True)
        assert accepted_null[key] is None, key


def test_history_xlsx_single_section_exports_only_requested_section_and_reuses_common_window_strings(
    history_case, monkeypatch
):
    """R6-MIN-3 + R6-OD-27 + R6-OD-28：单区 conditions/configurations XLSX 不投影无关 entries、不套 MAX_HISTORY_EXPORT_ROWS、
    比较范围与数据缺项仅遍历所选分区；entries XLSX 不计算对照分区；共同窗口直接复用已准入规范字符串免重调 isoformat。"""
    import io

    from openpyxl import load_workbook

    from core.services.workbench.history import metrics as history_metrics_mod
    from core.services.workbench.history import queries as history_queries_mod
    from core.services.workbench.history_entries import metric_window as metric_window_mod

    clone_run(history_case, "2026-09-13T09:00:00")
    client = api(history_case)
    snap_doc = read(client, timeline="run", comparison="same_conditions", metric_keys=["overdue_count"])
    snap_ref = snap_doc["meta"]["snapshot_ref"]
    assert snap_doc["data"]["totals"]["filtered"] >= 2

    # 1. R6-MIN-3：单区 conditions / configurations XLSX 不受 MAX_HISTORY_EXPORT_ROWS 限制且零调用 project_entry。
    with monkeypatch.context() as mp_single:
        mp_single.setattr(history_queries_mod, "MAX_HISTORY_EXPORT_ROWS", 1)
        mp_single.setattr(
            history_queries_mod,
            "project_entry",
            lambda *_a, **_kw: pytest.fail("单区对照 XLSX 不应投影无关历史条目"),
        )
        cond_xlsx = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": "same_conditions",
                "metric_keys": "overdue_count",
                "snapshot_ref": snap_ref,
                "format": "xlsx",
                "section": "conditions",
            },
        )
        conf_xlsx = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": "same_conditions",
                "metric_keys": "overdue_count",
                "snapshot_ref": snap_ref,
                "format": "xlsx",
                "section": "configurations",
            },
        )
    assert cond_xlsx.status_code == 200, cond_xlsx.get_data(as_text=True)
    assert conf_xlsx.status_code == 200, conf_xlsx.get_data(as_text=True)

    cond_wb = load_workbook(io.BytesIO(cond_xlsx.data), read_only=True, data_only=True)
    try:
        assert cond_wb.sheetnames == ["生产条件", "指标口径", "比较范围", "数据缺项"]
        cond_scope_map = {
            row[0]: (row[2] if len(row) > 2 else None)
            for row in cond_wb["比较范围"].iter_rows(min_row=2, values_only=True)
        }
        cond_scope_labels = set(cond_scope_map)
        assert "生产条件状态" in cond_scope_labels
        assert "算法配置状态" not in cond_scope_labels
        assert "比较.objective" not in cond_scope_labels
        assert "比较.metric_deltas" not in cond_scope_labels
        assert "条目记录类型" not in cond_scope_labels and "引用集合说明" not in cond_scope_labels
        assert "百分比输出方式" not in cond_scope_labels and "计算耗时单位" not in cond_scope_labels
        assert cond_scope_map["目录版本说明"] == "指标口径表列出当前指标目录"
        assert (
            cond_scope_map["导出记录数说明"]
            == "响应记录数包含所选主分区的对照数据行（无对照对时为1行说明行）；不含指标口径、比较范围、数据缺项三张附表"
        )
        assert all("历史条目表" not in str(val or "") for val in cond_scope_map.values())
    finally:
        cond_wb.close()

    conf_wb = load_workbook(io.BytesIO(conf_xlsx.data), read_only=True, data_only=True)
    try:
        assert conf_wb.sheetnames == ["算法配置", "指标口径", "比较范围", "数据缺项"]
        conf_scope_map = {
            row[0]: (row[2] if len(row) > 2 else None)
            for row in conf_wb["比较范围"].iter_rows(min_row=2, values_only=True)
        }
        conf_scope_labels = set(conf_scope_map)
        assert "算法配置状态" in conf_scope_labels and "比较.objective" in conf_scope_labels
        assert "生产条件状态" not in conf_scope_labels
        assert "比较.metric_deltas" not in conf_scope_labels
        assert "条目记录类型" not in conf_scope_labels and "引用集合说明" not in conf_scope_labels
        assert "百分比输出方式" not in conf_scope_labels and "计算耗时单位" not in conf_scope_labels
        assert conf_scope_map["目录版本说明"] == "指标口径表列出当前指标目录"
        assert (
            conf_scope_map["导出记录数说明"]
            == "响应记录数包含所选主分区的对照数据行（无对照对时为1行说明行）；不含指标口径、比较范围、数据缺项三张附表"
        )
        assert all("历史条目表" not in str(val or "") for val in conf_scope_map.values())
    finally:
        conf_wb.close()

    # 单区 entries XLSX 不计算条件与配置对照。
    with monkeypatch.context() as mp_entries:
        mp_entries.setattr(
            history_queries_mod,
            "condition_pair",
            lambda *_a, **_kw: pytest.fail("单区历史条目 XLSX 不应计算生产条件对照"),
        )
        mp_entries.setattr(
            history_queries_mod,
            "configuration_pair",
            lambda *_a, **_kw: pytest.fail("单区历史条目 XLSX 不应计算算法配置对照"),
        )
        entries_xlsx = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": "same_conditions",
                "metric_keys": "overdue_count",
                "snapshot_ref": snap_ref,
                "format": "xlsx",
                "section": "entries",
            },
        )
    assert entries_xlsx.status_code == 200, entries_xlsx.get_data(as_text=True)
    entries_wb = load_workbook(io.BytesIO(entries_xlsx.data), read_only=True, data_only=True)
    try:
        assert entries_wb.sheetnames == ["历史条目", "指标口径", "比较范围", "数据缺项"]
        entries_data_count = sum(1 for _row in entries_wb["历史条目"].iter_rows(min_row=2, values_only=True))
        assert int(entries_xlsx.headers["X-Workbench-Row-Count"]) == entries_data_count
        entries_scope_map = {
            row[0]: (row[2] if len(row) > 2 else None)
            for row in entries_wb["比较范围"].iter_rows(min_row=2, values_only=True)
        }
        assert entries_scope_map["目录版本说明"] == "指标口径表列出当前目录；每条历史指标的实际版本和来源保留在历史条目表"
        assert "百分比输出方式" in entries_scope_map and "计算耗时单位" in entries_scope_map
        assert "条目记录类型" in entries_scope_map and "引用集合说明" in entries_scope_map
        assert (
            entries_scope_map["导出记录数说明"]
            == "响应记录数包含主分区的指标值、引用明细和空/null占位行；不含指标口径、比较范围、数据缺项三张附表"
        )
    finally:
        entries_wb.close()

    expected_all_count_note = (
        "响应记录数包含主分区的指标值、引用明细、对照数据行（无对照对时每对照分区为1行说明行）和空/null占位行；"
        "不含指标口径、比较范围、数据缺项三张附表"
    )
    all_xlsx = client.get(
        BASE + "/export",
        query_string={
            "timeline": "run",
            "comparison": "same_conditions",
            "metric_keys": "overdue_count",
            "snapshot_ref": snap_ref,
            "format": "xlsx",
            "section": "all",
        },
    )
    assert all_xlsx.status_code == 200, all_xlsx.get_data(as_text=True)
    all_wb = load_workbook(io.BytesIO(all_xlsx.data), read_only=True, data_only=True)
    try:
        all_cond_sheet = list(all_wb["生产条件"].iter_rows(values_only=True))
        all_conf_sheet = list(all_wb["算法配置"].iter_rows(values_only=True))
        rec_idx = all_cond_sheet[0].index("记录类型")
        assert [row[rec_idx] for row in all_cond_sheet[1:]] == ["explanation"]
        assert [row[rec_idx] for row in all_conf_sheet[1:]] == ["explanation"]
        assert int(all_xlsx.headers["X-Workbench-Row-Count"]) == entries_data_count + 2
        all_scope_map = {
            row[0]: (row[2] if len(row) > 2 else None)
            for row in all_wb["比较范围"].iter_rows(min_row=2, values_only=True)
        }
        assert "百分比输出方式" in all_scope_map and "计算耗时单位" in all_scope_map
        assert all_scope_map["导出记录数说明"] == expected_all_count_note
    finally:
        all_wb.close()

    selected_entry_ref = snap_doc["data"]["entries"][0]["entry_ref"]
    reference_run_ref = snap_doc["data"]["entries"][1]["identity"]["run_ref"]
    paired_doc = read(
        client,
        timeline="run",
        comparison="same_conditions",
        metric_keys=["overdue_count"],
        selected_entry_ref=selected_entry_ref,
        reference_run_ref=reference_run_ref,
    )
    paired_all_xlsx = client.get(
        BASE + "/export",
        query_string={
            "timeline": "run",
            "comparison": "same_conditions",
            "metric_keys": "overdue_count",
            "selected_entry_ref": selected_entry_ref,
            "reference_run_ref": reference_run_ref,
            "snapshot_ref": paired_doc["meta"]["snapshot_ref"],
            "format": "xlsx",
            "section": "all",
        },
    )
    assert paired_all_xlsx.status_code == 200, paired_all_xlsx.get_data(as_text=True)
    paired_wb = load_workbook(io.BytesIO(paired_all_xlsx.data), read_only=True, data_only=True)
    try:
        paired_cond_sheet = list(paired_wb["生产条件"].iter_rows(values_only=True))
        paired_conf_sheet = list(paired_wb["算法配置"].iter_rows(values_only=True))
        paired_rec_idx = paired_cond_sheet[0].index("记录类型")
        paired_cond_rows = paired_cond_sheet[1:]
        paired_conf_rows = paired_conf_sheet[1:]
        assert paired_cond_rows and all(row[paired_rec_idx] == "field" for row in paired_cond_rows)
        assert paired_conf_rows and all(row[paired_rec_idx] == "field" for row in paired_conf_rows)
        assert int(paired_all_xlsx.headers["X-Workbench-Row-Count"]) == (
            entries_data_count + len(paired_cond_rows) + len(paired_conf_rows)
        )
        paired_scope_map = {
            row[0]: (row[2] if len(row) > 2 else None)
            for row in paired_wb["比较范围"].iter_rows(min_row=2, values_only=True)
        }
        assert paired_scope_map["导出记录数说明"] == expected_all_count_note
    finally:
        paired_wb.close()

    # 2. B2-R7-OD-18 & R3-m14：绝对共同窗口直接传递 LocalWindow，固定天数窗口在同一请求按 (source_start, days) 仅解算 1 次。
    seen_windows = []
    orig_resolve = metric_window_mod.resolve_history_window

    def spy_resolve(bounds, *, common_window=None, resource_window_days=7):
        window = orig_resolve(bounds, common_window=common_window, resource_window_days=resource_window_days)
        seen_windows.append((bounds, common_window, window["start"], window["end"]))
        return window

    with monkeypatch.context() as mp_win:
        mp_win.setattr(history_metrics_mod, "resolve_history_window", spy_resolve)
        win_doc = read(
            client,
            timeline="run",
            range_start="2026-09-09T08:00:00",
            range_end="2026-09-12T18:00:00",
            metric_keys=["overdue_count"],
        )
    assert win_doc["data"]["resource_window"]["mode"] == "absolute"
    assert seen_windows
    for passed_bounds, passed_arg, out_start, out_end in seen_windows:
        assert isinstance(passed_arg, LocalWindow) and passed_bounds is passed_arg
        assert out_start == passed_arg.start.isoformat() == "2026-09-09T08:00:00"
        assert out_end == passed_arg.end.isoformat() == "2026-09-12T18:00:00"

    fixed_calls = []
    orig_fixed = metric_window_mod.fixed_history_window

    def spy_fixed(start, days):
        fixed_calls.append((start, days))
        return orig_fixed(start, days)

    with monkeypatch.context() as mp_fixed:
        mp_fixed.setattr(metric_window_mod, "fixed_history_window", spy_fixed)
        mp_fixed.setattr(history_reading_mod, "fixed_history_window", spy_fixed)
        fixed_doc = read(
            client,
            timeline="run",
            comparison="same_conditions",
            resource_window_days=14,
            metric_keys=["overdue_count"],
            selected_entry_ref=selected_entry_ref,
            reference_run_ref=reference_run_ref,
        )
        assert fixed_doc["data"]["resource_window"]["mode"] == "fixed_days"
        assert len(fixed_doc["data"]["entries"]) >= 2
        assert len(fixed_calls) == len(set(fixed_calls)) == 1
        fixed_calls.clear()
        fixed_cond_xlsx = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": "same_conditions",
                "resource_window_days": "14",
                "metric_keys": "overdue_count",
                "selected_entry_ref": selected_entry_ref,
                "reference_run_ref": reference_run_ref,
                "snapshot_ref": fixed_doc["meta"]["snapshot_ref"],
                "format": "xlsx",
                "section": "conditions",
            },
        )
        assert fixed_cond_xlsx.status_code == 200, fixed_cond_xlsx.get_data(as_text=True)
        assert len(fixed_calls) == len(set(fixed_calls)) == 1


def test_trial_history_unrecorded_metric_path_is_none_and_count_only_query_skips_impacts(history_case, monkeypatch):
    """A13 & A21：试调采用条目查询未记录算法指标（elapsed_seconds）时 source.path 为 None（不谎报 plan_impacts），
    交付指标仍为 plan_impacts；仅请求准入计数指标时零调用 load_trial_impacts。"""
    client = api(history_case)

    # A13：elapsed_seconds 对试调来源未记录，source.path 必须为 None；overdue_count / total_tardiness_hours 为 plan_impacts。
    doc = read(client, timeline="official", metric_keys=["elapsed_seconds", "overdue_count", "total_tardiness_hours"])
    trial_entry = next(item for item in doc["data"]["entries"] if item["source_kind"] == "trial_adoption")
    elapsed = trial_entry["metrics"]["elapsed_seconds"]
    assert elapsed["state"] == "unavailable"
    assert elapsed["value"] is None
    assert elapsed["reason"]["code"] == "history_metric_not_recorded"
    assert elapsed["source"]["path"] is None
    assert trial_entry["metrics"]["overdue_count"]["source"]["path"] == "plan_impacts"
    assert trial_entry["metrics"]["total_tardiness_hours"]["source"]["path"] == "plan_impacts"

    # A21：仅请求 expected/deferred/unplanned 计数时，绝不查询 WorkbenchPlanImpacts（load_trial_impacts 0 次调用）。
    def forbid_impacts(*_args, **_kwargs):
        raise AssertionError("仅请求准入计数指标时不应调用 load_trial_impacts 查询 WorkbenchPlanImpacts")

    monkeypatch.setattr(history_reading_mod, "load_trial_impacts", forbid_impacts)
    counts_resp = client.get(
        BASE,
        query_string={
            "timeline": "official",
            "metric_keys": "expected_operation_count,deferred_operation_count,unplanned_operation_count",
        },
    )
    assert counts_resp.status_code == 200, counts_resp.get_json()
    counts_trial = next(
        item for item in counts_resp.get_json()["data"]["entries"] if item["source_kind"] == "trial_adoption"
    )
    for key in ("expected_operation_count", "deferred_operation_count", "unplanned_operation_count"):
        assert counts_trial["metrics"][key]["state"] == "complete"
        assert counts_trial["metrics"][key]["source"]["path"] == "head.admission"


def test_r2_a10_n06_history_real_source_provenance_and_zero_resource_deserialization(history_case, monkeypatch):
    """R2-A10 + N06：排队中无候选运行未产出指标路径为 None（准入计数为 decision_read_model.context）；
    候选根试调借用运行输入参数归因到真实 run capture.input.<key> 且 run_options 路径为 None；
    试调历史读取零反序列化 resources_json。"""
    from core.models import workbench_trial_scenario_archive as archive_mod
    from core.services.workbench.facts import trial_policy as trial_policy_mod

    case, refs = history_case, history_case.history_refs
    queued_ref = case.accept(key="r2-a10-queued-run-0001")["run_ref"]
    client = api(case)

    # 1. 排队中无候选运行：elapsed_seconds / type_changeover_count 路径为 None，expected/deferred 仍为 decision_read_model.context。
    queued_doc = read(
        client,
        timeline="run",
        selected_entry_ref="run:" + queued_ref,
        metric_keys=[
            "elapsed_seconds",
            "type_changeover_count",
            "expected_operation_count",
            "deferred_operation_count",
        ],
    )["data"]
    queued_metrics = queued_doc["selection"]["entry"]["metrics"]
    for key in ("elapsed_seconds", "type_changeover_count"):
        assert queued_metrics[key]["state"] == "unavailable"
        assert queued_metrics[key]["source"] == {"kind": "run", "ref": queued_ref, "path": None}
    for key in ("expected_operation_count", "deferred_operation_count"):
        assert queued_metrics[key]["state"] == "complete"
        assert queued_metrics[key]["source"] == {
            "kind": "run",
            "ref": queued_ref,
            "path": "decision_read_model.context",
        }

    # 2. 试调历史查询期间禁止反序列化 resources_json，并验证候选根试调借用的 6 项运行输入与 run_options 真实归因。
    def forbid_resources(*_args, **_kwargs):
        raise AssertionError("试调历史查询不应反序列化或校验 resources_json")

    monkeypatch.setattr(archive_mod, "validate_scenario_resources", forbid_resources)
    monkeypatch.setattr(trial_policy_mod, "validate_scenario_resources", forbid_resources)

    compared_rows = []
    cond_page = 1
    compared = None
    while True:
        compared = read(
            client,
            timeline="official",
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref="adoption:" + refs["trial_receipt_ref"],
            metric_keys=["overdue_count", "makespan_hours", "machine_utilization_ratio"],
            condition_page=cond_page,
            condition_size=50,
        )["data"]
        cond_block = compared["comparison"]["conditions"]
        compared_rows.extend(cond_block["rows"])
        if not cond_block["page"]["has_more"]:
            break
        cond_page += 1
    assert compared is not None
    planning_fields = (
        "start_date",
        "end_date",
        "ready_check",
        "missing_resource_policy",
        "completed_policy",
        "material_strategy",
    )
    cond_by_field = {
        row["field"]: row
        for row in compared_rows
        if row["category"] == "scope" and row["entity"]["key"] == "planning"
    }
    for key in planning_fields:
        assert key in cond_by_field, (key, sorted(cond_by_field))
        after_source = cond_by_field[key]["after"]["source"]
        assert after_source == {
            "kind": "run",
            "ref": refs["run_ref"],
            "path": "capture.input." + key,
        }, (key, after_source)

    run_option_rows = {
        row["field"]: row
        for row in compared["comparison"]["configurations"]["rows"]
        if row["entity"]["key"] == "run_options"
    }
    assert set(run_option_rows) == {"primary_objective", "target_objectives", "search_depth_tier"}
    for key in ("primary_objective", "target_objectives"):
        assert run_option_rows[key]["after"]["source"]["path"] is None, (key, run_option_rows[key]["after"])
    assert run_option_rows["search_depth_tier"]["after"]["source"] == {
        "kind": "run",
        "ref": refs["run_ref"],
        "path": "capture.input.search_depth_tier",
    }


def _all_condition_rows(client, **params):
    rows, page = [], 1
    while True:
        cond_block = read(client, condition_page=page, condition_size=50, **params)["data"]["comparison"]["conditions"]
        rows.extend(cond_block["rows"])
        if not cond_block["page"]["has_more"]:
            return rows
        page += 1


def test_r3_04_trial_history_freeze_policy_follows_save_time_config_not_admission_config(trial_case):
    """R3-04：建稿时关闭默认冻结窗口、保存前现场开启 3 天冻结窗口并移出 B1 保留 B2，
    历史条件必须读取保存时归档的 freeze_policy（path=saved.freeze_policy.hold_window）与 frozen_operation_refs；
    反之建稿时开启、保存前关闭冻结窗口，历史 hold_window 为 None 且冻结成员为空集。"""
    from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
    from tests.workbench.run_candidate_adoption_support import INTENT as CAND_INTENT
    from tests.workbench.trial_support import changed, create, read_scenario
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = trial_case
    case.config(freeze_window_enabled="no", freeze_window_days=3)
    case.batch("B2", due_date="2026-09-25")
    b2_op = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=3_600_000_000)
    case.conn.commit()
    b1_ref, b2_ref = operation_ref(case, case.op_id), operation_ref(case, b2_op)

    # 先跑一次关闭冻结窗口的真实排产并正式采用为 v1，兼作公开历史比较基准 run。
    accepted = case.accept(
        key="r3-04-ref-run-00001",
        settings=case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"),
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: datetime(2026, 9, 10, 8, 0), solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    ref_run_ref = accepted["run_ref"]
    cand_adopter = WorkbenchRunCandidateAdoptionService(
        case.conn,
        integration_enabled=True,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=lambda: datetime(2026, 9, 10, 8, 5),
    )
    cand_ref = run["candidates"][0]["candidate_ref"]
    cand_prev = cand_adopter.preview(cand_ref)
    assert cand_prev["validation"]["can_adopt"] is True, cand_prev["validation"]
    adopted_v1 = cand_adopter.adopt(
        cand_ref, cand_prev["write_context"]["write_token"], "r3-04-adopt-v1-0001", CAND_INTENT
    )
    assert adopted_v1["result"] == "committed", adopted_v1

    def _save_and_adopt(draft, *, name: str, key: str, ts: datetime):
        svc = WorkbenchTrialSaveAndAdoptService(
            case.conn,
            integration_enabled=True,
            context_factory=issue_write_context,
            context_admitter=admit_write_context,
            clock=lambda: ts,
        )
        prev = svc.preview_save_and_adopt(draft["draft_ref"], expected_revision=draft["revision"])
        assert prev["validation"]["can_adopt"] is True, prev["validation"]
        out = svc.save_and_adopt(
            draft["draft_ref"],
            prev["write_context"]["write_token"],
            key,
            {"name": name, "reason": "R3-04 冻结历史校验", "declared_operator": "计划员"},
        )
        assert out["result"] == "committed", out
        return out["data"]["scenario_ref"], out["receipt_ref"]

    # 1) 建稿时关闭冻结窗口 -> 现场开启 3 天冻结窗口 -> 移出 B1 保留 B2 -> 一步保存并采用（v2）。
    d_on = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r3-04-create-on-01")
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    b1_idx = next(idx for idx, task in enumerate(d_on["tasks"]) if task["operation_ref"] == b1_ref)
    moved_on = changed(
        case, d_on, task=b1_idx, start="2026-09-15T08:00:00", machine="M1", operator="O1", key="r3-04-move-on-01"
    )
    assert moved_on["validation"]["constraints_status"] == "warning"
    scenario_on, receipt_on = _save_and_adopt(
        moved_on, name="保存时开启冻结窗口", key="r3-04-sa-on-00001", ts=datetime(2026, 9, 10, 9, 0)
    )
    reopened_on = read_scenario(case.conn, scenario_on)
    assert reopened_on["frozen_operation_refs"] == [b2_ref]
    assert {"freeze_policy", "unplanned_execution"}.isdisjoint(reopened_on)

    # 2) 建稿时开启冻结窗口 -> 保存前现场关闭冻结窗口 -> 一步保存并采用（v3）。
    d_off = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="r3-04-create-off-01")
    case.config(freeze_window_enabled="no", freeze_window_days=3)
    scenario_off, receipt_off = _save_and_adopt(
        d_off, name="保存时关闭冻结窗口", key="r3-04-sa-off-0001", ts=datetime(2026, 9, 10, 10, 0)
    )
    reopened_off = read_scenario(case.conn, scenario_off)
    assert reopened_off["frozen_operation_refs"] == []
    assert {"freeze_policy", "unplanned_execution"}.isdisjoint(reopened_off)

    # 3) 公开决策历史对比：核验开启保存与关闭保存两侧的 hold_window 与 frozen_member。
    client = api(case)
    cond_on = _all_condition_rows(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=ref_run_ref,
        selected_entry_ref="adoption:" + receipt_on,
        metric_keys=["overdue_count"],
    )
    freeze_on = [row for row in cond_on if row["category"] == "freeze"]
    hold_on = next(row for row in freeze_on if row["entity"]["key"] == "planning" and row["field"] == "hold_window")
    assert hold_on["state"] == "different"
    assert hold_on["after"] == {
        "present": True,
        "state": "known",
        "value": {"start": "2026-09-09T00:00:00", "end": "2026-09-12T00:00:00"},
        "source": {"kind": "trial", "ref": scenario_on, "path": "saved.freeze_policy.hold_window"},
        "reason": None,
    }
    members_on = [row for row in freeze_on if row["field"] == "frozen_member"]
    assert [row["entity"]["key"] for row in members_on] == [b2_ref]
    assert members_on[0]["after"] == {
        "present": True,
        "state": "known",
        "value": True,
        "source": {"kind": "trial", "ref": scenario_on, "path": "saved.frozen_operation_refs"},
        "reason": None,
    }

    cond_off = _all_condition_rows(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=ref_run_ref,
        selected_entry_ref="adoption:" + receipt_off,
        metric_keys=["overdue_count"],
    )
    freeze_off = [row for row in cond_off if row["category"] == "freeze"]
    hold_off = next(row for row in freeze_off if row["entity"]["key"] == "planning" and row["field"] == "hold_window")
    assert hold_off["state"] == "equal"
    assert hold_off["after"] == {
        "present": True,
        "state": "known",
        "value": None,
        "source": {"kind": "trial", "ref": scenario_off, "path": "saved.freeze_policy.hold_window"},
        "reason": None,
    }
    assert [row for row in freeze_off if row["field"] == "frozen_member"] == []


def test_r3_10_absent_candidate_experiment_params_attribute_path_none_not_schedule_config(history_case):
    """R3-10：根运行对比候选派生试调及未产生候选的运行：缺席侧 chosen.* / used_params.* 均为
    present=False, state='known', source.path=None（不误指 tables.ScheduleConfig）；
    archived_settings 仍指 tables.ScheduleConfig；空比较侧保持单条 availability 与 state='unknown'。"""
    case, refs = history_case, history_case.history_refs
    queued_ref = case.accept(key="r3-10-queued-run-0001")["run_ref"]
    client = api(case)

    for timeline, selected_ref, expected_kind, expected_ref in (
        ("official", "adoption:" + refs["trial_receipt_ref"], "trial", refs["scenario_ref"]),
        ("run", "run:" + queued_ref, "run", queued_ref),
    ):
        compared = read(
            client,
            timeline=timeline,
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref=selected_ref,
            metric_keys=["overdue_count"],
        )["data"]
        cfg_rows = compared["comparison"]["configurations"]["rows"]
        chosen_by_field = {row["field"]: row for row in cfg_rows if row["entity"]["key"] == "chosen"}
        assert {"objective_name", "algo_mode"} <= set(chosen_by_field)
        for field, row in chosen_by_field.items():
            assert row["before"]["present"] is True and row["before"]["source"]["path"] == "candidate.artifact." + field
            assert row["after"] == {
                "present": False,
                "state": "known",
                "value": None,
                "source": {"kind": expected_kind, "ref": expected_ref, "path": None},
                "reason": None,
            }, (selected_ref, field, row["after"])

        used_rows = [row for row in cfg_rows if row["entity"]["key"] == "used_params"]
        assert used_rows
        for row in used_rows:
            assert row["after"] == {
                "present": False,
                "state": "known",
                "value": None,
                "source": {"kind": expected_kind, "ref": expected_ref, "path": None},
                "reason": None,
            }, (selected_ref, row["field"], row["after"])

        archived_rows = [row for row in cfg_rows if row["entity"]["key"] == "archived_settings"]
        assert archived_rows
        for row in archived_rows:
            assert row["after"]["present"] is True and row["after"]["state"] == "known"
            expected_prefix = "head.admission.facts.tables.ScheduleConfig[" if expected_kind == "trial" else "capture.facts.tables.ScheduleConfig["
            assert row["after"]["source"]["path"].startswith(expected_prefix), row["after"]

    # 空比较侧仍保持单条 availability 且 state="unknown"。
    empty_side = read(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=refs["run_ref"],
        metric_keys=["overdue_count"],
    )["data"]
    empty_cfg_rows = empty_side["comparison"]["configurations"]["rows"]
    avail_rows = [row for row in empty_cfg_rows if row["field"] == "availability"]
    assert len(avail_rows) == 1
    assert avail_rows[0]["entity"]["key"] == "algorithm" and avail_rows[0]["state"] == "unknown"
    assert avail_rows[0]["after"]["state"] == "unknown"
    assert avail_rows[0]["after"]["source"] == {"kind": "empty", "ref": None, "path": None}


def test_non_a10_trial_history_skips_scenario_archives_and_counts_resources_bytes_limit(history_case, monkeypatch):
    """Non-A #10：试调决策历史读取不调用整份归档读取 ``scenario_archives``，validate_scenario_resources 0 次调用；
    它与窄读头 ``scenario_header_without_resources`` 读方案表的语句都不把 resources_json 正文选回，SQL 测得的
    resources_bytes 严格计入 MAX_TRIAL_BYTES 总字节上限。"""
    from flask import g

    from core.models import workbench_trial_scenario_archive as archive_mod
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.facts import trial_policy as trial_policy_mod
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
    from tests.workbench.trial_support import load_verified_scenario

    case, refs = history_case, history_case.history_refs
    client = api(case)
    statements = []
    case.app.before_request(lambda: g.db.set_trace_callback(statements.append))

    def forbid_resources(*_args, **_kwargs):
        raise AssertionError("试调历史窄读不应拉取或校验 resources_json")

    with monkeypatch.context() as mp:
        mp.setattr(archive_mod, "validate_scenario_resources", forbid_resources)
        mp.setattr(trial_policy_mod, "validate_scenario_resources", forbid_resources)
        mp.setattr(WorkbenchTrialRepository, "scenario_archives", forbid_resources)
        compared = read(
            client,
            timeline="official",
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref="adoption:" + refs["trial_receipt_ref"],
            metric_keys=["overdue_count", "makespan_hours"],
        )
    assert compared["ok"] is True

    repo = WorkbenchTrialRepository(case.conn)
    header_reads, archive_reads = [], []
    case.conn.set_trace_callback(header_reads.append)
    try:
        narrow = repo.scenario_header_without_resources(refs["scenario_ref"])
        case.conn.set_trace_callback(archive_reads.append)
        repo.scenario_archives(refs["scenario_ref"])
    finally:
        case.conn.set_trace_callback(None)
    # 正对照：整份归档读取把 resources_json 选回，检查器抓得到；试调历史请求与窄读头确实读了方案表，却没有一条整列选回。
    assert whole_column_reads(archive_reads, "resources_json"), archive_reads
    for reads in (statements, header_reads):
        assert any("WorkbenchTrialScenarios" in sql for sql in reads), reads
        assert whole_column_reads(reads, "resources_json") == []

    # 精确核验 SQL 测得的 resources_bytes 计入总字节上限 MAX_TRIAL_BYTES。
    assert narrow is not None and "resources_json" not in narrow and narrow["resources_bytes"] > 0
    total_bytes = (
        narrow["resources_bytes"]
        + len(narrow["snapshot_json"].encode("utf-8"))
        + sum(
            len(row["current_json"].encode("utf-8")) + len(row["payload_json"].encode("utf-8"))
            for row in repo.iter_scenario_rows(refs["scenario_ref"])
        )
    )
    with monkeypatch.context() as mp:
        mp.setattr(archive_mod, "MAX_TRIAL_BYTES", total_bytes)
        with candidate_read_snapshot(case.conn):
            loaded = load_verified_scenario(case.conn, refs["scenario_ref"])
        assert loaded.resources == {}
        mp.setattr(archive_mod, "MAX_TRIAL_BYTES", total_bytes - 1)
        with pytest.raises(WorkbenchCommandRejected) as over_total:
            with candidate_read_snapshot(case.conn):
                load_verified_scenario(case.conn, refs["scenario_ref"])
        assert (over_total.value.code, over_total.value.status) == ("query_too_large", 413)
        mp.setattr(archive_mod, "MAX_TRIAL_BYTES", narrow["resources_bytes"] - 1)
        with pytest.raises(WorkbenchCommandRejected) as over_res:
            with candidate_read_snapshot(case.conn):
                load_verified_scenario(case.conn, refs["scenario_ref"])
        assert (over_res.value.code, over_res.value.status) == ("query_too_large", 413)


def test_a09_algorithm_family_declared_symmetrically_and_schedule_config_indexed_once(history_case, monkeypatch):
    """A09 + Non-A #11：单侧有资料对比空侧时，有资料侧在 algorithm/availability 精确报 known/present=False/
    reason=None 且路径指向 tables.ScheduleConfig（不再落入公共 absent() 错标 unknown/not_recorded）；
    双有资料时不生成 algorithm/availability 占位行，且默认不重排配置在 _freeze 与 _experiments 间仅建一次 ScheduleConfig 索引。"""
    case, refs = history_case, history_case.history_refs
    client = api(case)

    empty_cell = {
        "present": True,
        "state": "unknown",
        "value": None,
        "source": {"kind": "empty", "ref": None, "path": None},
        "reason": {"code": "not_recorded", "message": "原保存资料缺少这一项，条件未知。"},
    }

    # 1. 对称单侧：只选参考运行 vs 只选当前运行 / 只选当前试调采用。
    cases = (
        (
            {"timeline": "official", "reference_run_ref": refs["run_ref"]},
            "before",
            "after",
            {"kind": "run", "ref": refs["run_ref"], "path": "capture.facts.tables.ScheduleConfig"},
        ),
        (
            {"timeline": "run", "selected_entry_ref": "run:" + refs["run_ref"]},
            "after",
            "before",
            {"kind": "run", "ref": refs["run_ref"], "path": "capture.facts.tables.ScheduleConfig"},
        ),
        (
            {"timeline": "official", "selected_entry_ref": "adoption:" + refs["trial_receipt_ref"]},
            "after",
            "before",
            {"kind": "trial", "ref": refs["scenario_ref"], "path": "head.admission.facts.tables.ScheduleConfig"},
        ),
    )
    for params, known_side, absent_side, expected_source in cases:
        doc = read(client, comparison="same_conditions", metric_keys=["overdue_count"], **params)["data"]
        cfg_rows = doc["comparison"]["configurations"]["rows"]
        avail_rows = [row for row in cfg_rows if row["field"] == "availability"]
        assert len(avail_rows) == 1, (params, avail_rows)
        avail = avail_rows[0]
        assert avail["category"] == "algorithm" and avail["entity"]["key"] == "algorithm"
        assert avail["state"] == "unknown"
        assert avail[known_side] == {
            "present": False,
            "state": "known",
            "value": None,
            "source": expected_source,
            "reason": None,
        }, (params, avail[known_side])
        assert avail[absent_side] == empty_cell, (params, avail[absent_side])

    # 2. 双空侧仍只保留单条 algorithm/availability 未知行。
    both_empty = read(client, timeline="run", comparison="same_conditions", metric_keys=["overdue_count"])["data"]
    both_empty_avail = [
        row for row in both_empty["comparison"]["configurations"]["rows"] if row["field"] == "availability"
    ]
    assert len(both_empty_avail) == 1
    assert both_empty_avail[0]["entity"]["key"] == "algorithm" and both_empty_avail[0]["state"] == "unknown"
    assert both_empty_avail[0]["before"] == empty_cell and both_empty_avail[0]["after"] == empty_cell

    # 3. 双有资料默认配置比较：无 algorithm/availability 占位行，且同一次比较内 _freeze 与 _experiments 共用单次 ScheduleConfig 索引。
    from core.services.workbench.history_entries.conditions_source import ConditionSource

    config_reads = Counter()
    real_table = ConditionSource.table

    def count_schedule_config(self, name):
        if name == "ScheduleConfig":
            config_reads[(self.kind, self.ref)] += 1
        return real_table(self, name)

    with monkeypatch.context() as mp:
        mp.setattr(ConditionSource, "table", count_schedule_config)
        both_known = read(
            client,
            timeline="official",
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref="adoption:" + refs["trial_receipt_ref"],
            metric_keys=["overdue_count"],
        )["data"]
    both_known_cfg = both_known["comparison"]["configurations"]["rows"]
    assert [row for row in both_known_cfg if row["field"] == "availability"] == []
    assert config_reads[("run", refs["run_ref"])] == 1, dict(config_reads)
    assert config_reads[("trial", refs["scenario_ref"])] == 1, dict(config_reads)


def _read_all_conditions(client, **params):
    rows, page, last_doc = [], 1, None
    while True:
        last_doc = read(client, condition_page=page, condition_size=50, **params)
        cond = last_doc["data"]["comparison"]["conditions"]
        rows.extend(cond["rows"])
        if not cond["page"]["has_more"]:
            break
        page += 1
    return last_doc, rows


def _export_condition_csv_rows(client, snapshot_ref, **params):
    query = {**params, "snapshot_ref": snapshot_ref, "format": "csv", "section": "conditions"}
    if isinstance(query.get("metric_keys"), (list, tuple)):
        query["metric_keys"] = ",".join(query["metric_keys"])
    res = client.get(BASE + "/export", query_string=query)
    assert res.status_code == 200, res.get_data(as_text=True)
    parsed = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig"))))
    return res, parsed[0], parsed[1:]


def test_r5_a3_history_conditions_capture_pinned_finish_estimate_open_pause_and_outside_wip_segments(trial_case):
    """R5-A3：决策历史 GET、默认 7 日同条件趋势与双侧 CSV 均完整捕获批次钉死（含试调准入钉死）、
    在制预计完工、登记/取消开放暂停与范围外 partial/started 工序窗口内实占段。"""
    from datetime import date

    from core.services.workbench.batch.pinning import WorkbenchBatchPinService
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.run.preflight import PreflightService
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.run_jobs_support import service as run_service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = trial_case
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M1", operator_id="O1", unit_us=3_600_000_000)
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()

    adopter = service(case.conn)
    b1_ref = case.ref("batch", "B1")
    op1_ref = operation_ref(case, case.op_id)

    def run_once(key, *batches, evaluated_at, start_date="2026-09-09"):
        prepared = PreflightService(case.conn).evaluate_input(
            case.settings(*batches, start_date=start_date),
            material_day=date.today().isoformat(),
            evaluated_at=evaluated_at,
        )
        input_ref = issue_preflight_input_token(prepared)[0]
        svc = run_service(case.conn, clock=lambda: evaluated_at)
        preview = svc.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
        assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
        accepted = svc.accept(input_ref, preview["write_context"]["write_token"], "r5-a3-history-run-" + key)
        executed = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        assert executed["state"] in ("complete", "partial"), executed
        return executed["run_ref"], executed["candidates"]

    def assert_diff(client, ref_run, sel_entry, *, timeline="run", expected_fields):
        doc, cond_rows = _read_all_conditions(
            client,
            timeline=timeline,
            comparison="same_conditions",
            reference_run_ref=ref_run,
            selected_entry_ref=sel_entry,
            metric_keys=["makespan_hours"],
        )
        cond = doc["data"]["comparison"]["conditions"]
        assert cond["state"] == "different" and cond["summary"]["different"] > 0
        points = {pt["entry_ref"]: pt for pt in doc["data"]["trend"]["points"]}
        assert points[sel_entry]["condition_state"] == "different"
        diff_rows = [row for row in cond_rows if row["state"] == "different"]
        assert expected_fields.issubset({row["field"] for row in diff_rows}), (expected_fields, diff_rows)

        _res, headers, csv_rows = _export_condition_csv_rows(
            client,
            doc["meta"]["snapshot_ref"],
            timeline=timeline,
            comparison="same_conditions",
            reference_run_ref=ref_run,
            selected_entry_ref=sel_entry,
            metric_keys=["makespan_hours"],
        )
        f_idx, s_idx = headers.index("字段"), headers.index("对照状态")
        csv_diff_fields = {row[f_idx] for row in csv_rows if row[s_idx] == "different"}
        assert expected_fields.issubset(csv_diff_fields), (expected_fields, csv_diff_fields)
        return cond_rows

    # 先在不带 B1 的初始空底盘下生成只含 B2 的候选 cand_b2，供后续 ④ 构造范围外在制 B1 试调对比。
    run_b2_only, cands_b2 = run_once("b2-only", "B2", evaluated_at=datetime(2026, 9, 9, 7, 50))
    cand_b2 = cands_b2[0]["candidate_ref"]

    # 1. 发布 v1（B1 + B2），对 B1 报工部分完工并设预计完工 16:00 -> 17:00。
    run_v1, cands_v1 = run_once("v1", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 8, 0))
    cand_v1 = cands_v1[0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "r5-a3-history-adopt-v1", INTENT)["data"]["official_plan"]

    # 先验证 ② 批次钉死（运行 vs 运行，以及候选根试调准入钉死）。
    run_unpinned, cands_unpinned = run_once("unpinned", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 8, 10))
    cand_unpinned = next(
        (item["candidate_ref"] for item in cands_unpinned if item["strategy_role"] == "minimal_change"),
        cands_unpinned[0]["candidate_ref"],
    )
    pin_res = WorkbenchBatchPinService(case.conn).set_pin(b1_ref, {"pinned": True}, request_key="r5-a3-pin-b1-001")
    assert pin_res["result"] == "committed", pin_res
    run_pinned, _ = run_once("pinned", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 8, 15))

    # 基于未钉死的 cand_unpinned 建候选根试调：rows[].original.batch.pinned 仍是 0，但建稿准入 tables.Batches 已是 pinned=1。
    saved_cand_pin = saved_scenario(case, {"base": {"candidate_ref": cand_unpinned}}, changed=False, suffix="r5-a3-cand-pin")
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history_entries.packets import RunPacket, TrialPacket
    from tests.workbench.trial_support import load_verified_scenario

    cand_scenario = load_verified_scenario(case.conn, saved_cand_pin["scenario_ref"])
    assert any(row["original"]["batch_ref"] == b1_ref and not row["original"]["batch"]["pinned"] for row in cand_scenario.rows)
    store = CandidateStore(case.conn)
    with candidate_read_snapshot(case.conn):
        cap_unpinned = store.capture(run_unpinned)
        unpinned_packet = RunPacket(
            run_unpinned, cap_unpinned, store.generation_facts(cap_unpinned),
            store.receipt(store.run(run_unpinned)), store.candidate(cand_unpinned), store.tasks(cand_unpinned),
        )
    cand_trial_packet = TrialPacket(
        cand_scenario.saved["scenario_ref"],
        cand_scenario.saved, cand_scenario.head, cand_scenario.rows, cand_scenario.origin,
    )
    cand_trial_cmp = compare_conditions(
        unpinned_packet,
        cand_trial_packet,
        LocalWindow(datetime(2026, 9, 9, 0, 0), datetime(2026, 9, 16, 0, 0), end_inclusive=False),
    )["conditions"]
    cand_pin_row = next(row for row in cand_trial_cmp["rows"] if row["entity"]["key"] == b1_ref and row["field"] == "pinned")
    assert cand_pin_row["state"] == "different"
    assert cand_pin_row["before"]["value"] is False and cand_pin_row["after"]["value"] is True
    assert cand_pin_row["after"]["source"]["path"].startswith("head.admission.facts.tables.Batches[")

    # 基于正式计划 v1 建试调并正式采用（建稿时 B1 已钉死），验证正式采用历史 GET / 趋势 / CSV 全链识别 pinned 差异。
    saved_pin = saved_scenario(case, {"base": {"plan_ref": v1["plan_ref"]}}, changed=False, suffix="r5-a3-pin")
    t_adopter = trial_adopter(case.conn)
    t_prev = t_adopter.preview(saved_pin["scenario_ref"])
    assert t_prev["validation"]["can_adopt"] is True, t_prev["validation"]["issues"]
    adopted_pin = t_adopter.adopt(
        saved_pin["scenario_ref"], t_prev["write_context"]["write_token"], "r5-a3-trial-pin-adopt", INTENT
    )
    assert adopted_pin["ok"], adopted_pin
    trial_pin_entry = "adoption:" + adopted_pin["receipt_ref"]
    cur_version = adopted_pin["data"]["official_plan"]["version"]

    # 取消钉死以便继续测预计完工与暂停。
    unpin_res = WorkbenchBatchPinService(case.conn).set_pin(b1_ref, {"pinned": False}, request_key="r5-a3-unpin-b1-001")
    assert unpin_res["result"] == "committed", unpin_res

    # ① 在制预计完工：16:00 -> 17:00。
    rep1 = case.command(
        "create",
        case.task(cur_version, case.op_id),
        case.values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0),
    )
    assert rep1["result"] == "committed", rep1
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5))
    eta1 = progress.set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T16:00:00", "declared_operator": "调度员"}, request_key="r5-a3-history-eta-1"
    )
    assert eta1["result"] == "committed", eta1
    run_eta_1, _ = run_once("eta-1", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 9, 10))

    eta2 = progress.set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T17:00:00", "declared_operator": "调度员"}, request_key="r5-a3-history-eta-2"
    )
    assert eta2["result"] == "committed", eta2
    run_eta_2, _ = run_once("eta-2", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 9, 15))

    # ③ 登记与取消开放暂停。
    pause_svc = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 20))
    paused = pause_svc.register_pause(op1_ref, {"reason": "等待检验", "declared_operator": "调度员"}, request_key="r5-a3-history-pause-1")
    assert paused["result"] == "committed", paused
    pause_ref = paused["data"]["pause_ref"]
    run_paused, _ = run_once("paused", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 9, 25))

    cancel_svc = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 30))
    canceled = cancel_svc.cancel_pause(op1_ref, {"pause_ref": pause_ref}, request_key="r5-a3-history-cancel-pause-1")
    assert canceled["result"] == "committed", canceled
    eta3 = cancel_svc.set_finish_estimate(
        op1_ref, {"estimated_finish_at": "2026-09-09T17:00:00", "declared_operator": "调度员"}, request_key="r5-a3-history-eta-3"
    )
    assert eta3["result"] == "committed", eta3
    run_unpaused, _ = run_once("unpaused", "B1", "B2", evaluated_at=datetime(2026, 9, 9, 9, 35))

    # ④ 范围外 partial/started 工序在相关资源补录窗口内报工段（含闭合段、暂停截断开放段与静默摘要变动验证）：
    # 全程走真实可达路径——基于初始空底盘只含 B2 的 cand_b2，在当前正式版 cur_version 的 B1 真实报工与登记暂停前后
    # 依次派生试调 saved_out_1 / saved_out_2 / saved_out_3，不手工篡改正式版。
    saved_out_1 = saved_scenario(case, {"base": {"candidate_ref": cand_b2}}, changed=False, suffix="r5-a3-out-1")
    rep2_row = case.command(
        "create",
        case.task(cur_version, case.op_id),
        case.values(1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=1.0),
    )["data"]["rows"][0]
    assert rep2_row["report_ref"]
    saved_out_2 = saved_scenario(case, {"base": {"candidate_ref": cand_b2}}, changed=False, suffix="r5-a3-out-2")
    rep3_row = case.command(
        "create",
        case.task(cur_version, case.op_id),
        case.values(None, actual_start="2026-09-09T11:10:00", actual_end=None, effective_processing_hours=None),
    )["data"]["rows"][0]
    assert rep3_row["report_ref"]
    out_pause = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 11, 40)).register_pause(
        op1_ref, {"reason": "外在制暂停", "declared_operator": "调度员"}, request_key="r5-a3-history-out-pause-1"
    )
    assert out_pause["result"] == "committed", out_pause
    saved_out_3 = saved_scenario(case, {"base": {"candidate_ref": cand_b2}}, changed=False, suffix="r5-a3-out-3")

    client = api(case)
    # 断言 ② 运行 vs 运行钉死 + 候选运行 vs 试调准入钉死。
    pin_rows = assert_diff(client, run_unpinned, "run:" + run_pinned, expected_fields={"pinned"})
    pin_row = next(row for row in pin_rows if row["entity"]["key"] == b1_ref and row["field"] == "pinned")
    assert pin_row["before"]["value"] is False and pin_row["after"]["value"] is True
    assert pin_row["after"]["source"]["path"].startswith("capture.facts.tables.Batches[")

    trial_pin_rows = assert_diff(client, run_unpinned, trial_pin_entry, timeline="official", expected_fields={"pinned"})
    trial_pin_row = next(row for row in trial_pin_rows if row["entity"]["key"] == b1_ref and row["field"] == "pinned")
    assert trial_pin_row["before"]["value"] is False and trial_pin_row["after"]["value"] is True
    assert trial_pin_row["after"]["source"]["path"].startswith("head.admission.facts.tables.Batches[")

    # 断言 ① 预计完工 16:00 -> 17:00。
    eta_rows = assert_diff(client, run_eta_1, "run:" + run_eta_2, expected_fields={"finish_estimate"})
    eta_row = next(row for row in eta_rows if row["entity"]["key"] == op1_ref and row["field"] == "finish_estimate")
    assert eta_row["before"]["value"] == "2026-09-09T16:00:00" and eta_row["after"]["value"] == "2026-09-09T17:00:00"

    # 断言 ③ 登记与取消开放暂停（不含 reason）。
    pause_rows = assert_diff(client, run_eta_2, "run:" + run_paused, expected_fields={"open_pause_ref", "open_pause_at"})
    assert all(row["field"] != "reason" for row in pause_rows)
    ref_row = next(row for row in pause_rows if row["entity"]["key"] == op1_ref and row["field"] == "open_pause_ref")
    assert ref_row["before"]["state"] == "known" and ref_row["before"]["value"] is None
    assert ref_row["after"]["value"] == pause_ref and ref_row["after"]["source"]["path"].endswith(".open_pause.pause_ref")

    unpause_rows = assert_diff(client, run_paused, "run:" + run_unpaused, expected_fields={"open_pause_ref", "open_pause_at"})
    unpause_ref_row = next(row for row in unpause_rows if row["entity"]["key"] == op1_ref and row["field"] == "open_pause_ref")
    assert unpause_ref_row["before"]["value"] == pause_ref and unpause_ref_row["after"]["value"] is None

    # 断言 ④ 范围外 partial/started 补录新报工段与暂停截断段（actual_end 指向 .open_pause.paused_at），
    # 同时核验来源候选运行 run_b2_only 与派生试调对照以及静态条件摘要变化。
    from core.services.workbench.history_entries.conditions import extract_entry_condition_digests

    def _trial_packet(saved_info):
        loaded = load_verified_scenario(case.conn, saved_info["scenario_ref"])
        return TrialPacket(
            loaded.saved["scenario_ref"],
            loaded.saved, loaded.head, loaded.rows, loaded.origin,
        )

    cmp_win = LocalWindow(datetime(2026, 9, 9, 0, 0), datetime(2026, 9, 16, 0, 0), end_inclusive=False)
    pkt_out_1, pkt_out_2, pkt_out_3 = _trial_packet(saved_out_1), _trial_packet(saved_out_2), _trial_packet(saved_out_3)
    out_add_cmp = compare_conditions(pkt_out_1, pkt_out_2, cmp_win)["conditions"]
    assert out_add_cmp["state"] == "different"
    assert any(
        row["category"] == "execution_baseline"
        and row["entity"]["key"].startswith(op1_ref + ":outside_actual:")
        and row["field"] == "actual_end"
        and row["before"]["present"] is False
        and row["after"]["value"] == "2026-09-09T11:00:00"
        for row in out_add_cmp["rows"]
    )
    out_pause_cmp = compare_conditions(pkt_out_2, pkt_out_3, cmp_win)["conditions"]
    assert out_pause_cmp["state"] == "different"
    assert any(
        row["category"] == "execution_baseline"
        and row["entity"]["key"].startswith(op1_ref + ":outside_actual:")
        and row["field"] == "actual_end"
        and row["after"]["value"] == "2026-09-09T11:40:00"
        and row["after"]["source"]["path"].endswith(".open_pause.paused_at")
        for row in out_pause_cmp["rows"]
    )
    with candidate_read_snapshot(case.conn):
        cap_b2 = store.capture(run_b2_only)
        pkt_b2_run = RunPacket(
            run_b2_only, cap_b2, store.generation_facts(cap_b2),
            store.receipt(store.run(run_b2_only)), store.candidate(cand_b2), store.tasks(cand_b2),
        )
    run_vs_trial_out = compare_conditions(pkt_b2_run, pkt_out_2, cmp_win)["conditions"]
    assert run_vs_trial_out["state"] == "different"
    assert any(
        row["category"] == "execution_baseline"
        and row["entity"]["key"].startswith(op1_ref + ":outside_actual:")
        and row["field"] == "actual_end"
        and row["before"]["present"] is False
        and row["after"]["value"] == "2026-09-09T11:00:00"
        for row in run_vs_trial_out["rows"]
    )
    _, d1, _ = extract_entry_condition_digests(pkt_out_1, cmp_win)
    _, d2, _ = extract_entry_condition_digests(pkt_out_2, cmp_win)
    _, d3, _ = extract_entry_condition_digests(pkt_out_3, cmp_win)
    assert d1 is not None and d2 is not None and d3 is not None and len({d1, d2, d3}) == 3


def test_r5_a4_eight_categories_and_empty_subfamilies_report_known_absent(trial_case):
    """R5-A4：单选全已知有资料时八大类 availability 在有资料侧全报 known/present=False/reason=None；
    存在未知子族时对应大类 availability 在可用侧准确报 unknown、其余已知大类保持 known 且不重复生成 availability 行；
    双侧有资料（纯自制 vs 外协+新资源+到货）时纯自制侧对缺失外协/供应商/到货/未入选资源窗口均报 known/present=False；
    静态投影与动态窗口日历基线职责边界保持分离。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.history_entries.packets import RunPacket
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_support import official

    case = trial_case
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)

    # 运行 1：纯自制批次 B1（无外协、无供应商、无物料到货，仅 M1/O1）。
    acc1 = case.accept(key="r5-a4-internal-only", settings=case.settings("B1", start_date="2026-09-09"))
    r1 = worker.execute(acc1["run_ref"], admit_claim=nullcontext(True))
    assert r1["state"] in ("complete", "partial"), r1
    run_internal = r1["run_ref"]

    # 准备含外协、供应商、独立自制资源（M99/O99）与物料到货的批次 B_EXT。
    case.conn.executescript(
        """
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Drilling','internal'), ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂一');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Machines(machine_id,name) VALUES ('M99','Drill M99');
        INSERT INTO Operators(operator_id,name) VALUES ('O99','Op O99');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M99','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O99','T2');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O99','M99');
        INSERT INTO Materials(material_id,name,unit) VALUES ('MAT1','钢材','kg');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_MIX','混合件','yes');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us)
        VALUES ('P_MIX',10,'T2','Drilling','internal',720000000,1800000000);
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us)
        VALUES ('P_MIX',20,'EXT','External','external','S1',172800000000);
        """
    )
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        case.conn.execute(
            "INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
            "VALUES ('B_EXT','P_MIX',2,'2026-09-25','yes')"
        )
        writer = TemplateLineageWriter(case.conn)
        facts = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat())).load()
        part_ops = [row for row in facts["PartOperations"] if row["part_no"] == "P_MIX" and row["status"] == "active"]
        writer.copy_prepared_templates([TemplateCopyTarget("B_EXT", writer.prepare_templates(part_ops, facts=facts, groups={}))])
        cur = case.conn.execute(
            "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,reviewed_batch_quantity,quantity_review_required) "
            "VALUES ('B_EXT','MAT1',10,10,'yes',2,0)"
        )
        case.conn.execute(
            "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?, '2026-09-10', 6)",
            (cur.lastrowid,),
        )

    acc2 = case.accept(key="r5-a4-ext-mix-0001", settings=case.settings("B_EXT", start_date="2026-09-09"))
    r2 = worker.execute(acc2["run_ref"], admit_claim=nullcontext(True))
    assert r2["state"] in ("complete", "partial"), r2
    run_ext = r2["run_ref"]

    client = api(case)
    all_categories = {
        "scope", "batch", "requirements", "materials_outsource",
        "calendar_downtime", "resource_qualifications", "execution_baseline", "freeze",
    }

    # 1. 单选全已知有资料运行（仅 reference 含窗口与仅 selected 两侧对称）：8 大类 availability 在有资料侧全为 known/present=False/reason=None。
    for params, known_side, absent_side in (
        (
            {
                "reference_run_ref": run_internal,
                "range_start": "2026-09-09T00:00:00",
                "range_end": "2026-09-10T00:00:00",
            },
            "before",
            "after",
        ),
        ({"selected_entry_ref": "run:" + run_internal}, "after", "before"),
    ):
        _doc, rows = _read_all_conditions(
            client, timeline="run", comparison="same_conditions", metric_keys=["makespan_hours"], **params
        )
        top_avail_rows = [
            row for row in rows if row["field"] == "availability" and row["entity"]["key"] == row["category"]
        ]
        sub_avail_rows = [
            row for row in rows if row["field"] == "availability" and row["entity"]["key"] != row["category"]
        ]
        assert len(top_avail_rows) == len(all_categories) and sub_avail_rows == []
        avail_by_cat = {row["category"]: row for row in top_avail_rows}
        assert set(avail_by_cat) == all_categories, avail_by_cat
        for cat, row in avail_by_cat.items():
            assert row["state"] == "unknown", (cat, row)
            assert row[known_side]["state"] == "known", (cat, row[known_side])
            assert row[known_side]["present"] is False and row[known_side]["value"] is None
            assert row[known_side]["reason"] is None, (cat, row[known_side])
            assert row[absent_side]["state"] == "unknown" and row[absent_side]["source"]["kind"] == "empty"

    # 1b. 单选可用条目存在未知子族时，对应大类 availability 在可用侧准确报 unknown，其余已知大类仍报 known，且不重复生成多余 availability 行：
    # (a) 仅选 reference 且未指定绝对统计窗（window is None -> calendar_resources 为 unknown）：
    _doc, ref_no_win_rows = _read_all_conditions(
        client,
        timeline="run",
        comparison="same_conditions",
        reference_run_ref=run_internal,
        metric_keys=["makespan_hours"],
    )
    top_ref_no_win = [
        row for row in ref_no_win_rows if row["field"] == "availability" and row["entity"]["key"] == row["category"]
    ]
    sub_ref_no_win = [
        (row["category"], row["entity"]["key"])
        for row in ref_no_win_rows
        if row["field"] == "availability" and row["entity"]["key"] != row["category"]
    ]
    assert len(top_ref_no_win) == len(all_categories)
    assert sub_ref_no_win == [("calendar_downtime", "calendar_resources")]
    ref_no_win_by_cat = {row["category"]: row for row in top_ref_no_win}
    cal_top = ref_no_win_by_cat["calendar_downtime"]
    assert cal_top["state"] == "unknown"
    assert cal_top["before"]["state"] == "unknown" and cal_top["before"]["present"] is False
    assert cal_top["before"]["reason"]["code"] == "history_window_start_missing"
    assert cal_top["after"]["state"] == "unknown" and cal_top["after"]["source"]["kind"] == "empty"
    for cat in all_categories - {"calendar_downtime"}:
        row = ref_no_win_by_cat[cat]
        assert row["before"]["state"] == "known" and row["before"]["present"] is False and row["before"]["reason"] is None

    # (b) 刚受理未跑完的运行（raw_tasks is None）且开启默认不重排时段：首版排产（受理时没有正式计划）设下的时段不生效，
    # 冻结成员已知为空；已有正式计划时成员要等候选任务才知道（frozen_members 为 unknown）。
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    queued_first = case.accept(
        key="r5-a4-queued-first-0001", settings=case.settings("B1", start_date="2026-09-09")
    )["run_ref"]
    _doc, queued_first_rows = _read_all_conditions(
        client,
        timeline="run",
        state="queued",
        comparison="same_conditions",
        selected_entry_ref="run:" + queued_first,
        metric_keys=["makespan_hours"],
    )
    assert [row for row in queued_first_rows if row["field"] == "availability" and row["entity"]["key"] != row["category"]] == []
    first_hold = next(row for row in queued_first_rows if row["field"] == "hold_window")
    assert first_hold["after"]["state"] == "known" and first_hold["after"]["value"] is None
    official(case)
    queued_freeze = case.accept(
        key="r5-a4-queued-freeze-0001", settings=case.settings("B1", start_date="2026-09-09")
    )["run_ref"]
    case.config(freeze_window_enabled="no", freeze_window_days=0)
    _doc, queued_rows = _read_all_conditions(
        client,
        timeline="run",
        state="queued",
        comparison="same_conditions",
        selected_entry_ref="run:" + queued_freeze,
        metric_keys=["makespan_hours"],
    )
    top_queued = [
        row for row in queued_rows if row["field"] == "availability" and row["entity"]["key"] == row["category"]
    ]
    sub_queued_rows = [
        row
        for row in queued_rows
        if row["field"] == "availability" and row["entity"]["key"] != row["category"]
    ]
    assert len(top_queued) == len(all_categories)
    assert [(row["category"], row["entity"]["key"]) for row in sub_queued_rows] == [("freeze", "frozen_members")]
    frozen_avail = sub_queued_rows[0]
    assert frozen_avail["entity"] == {"key": "frozen_members", "label": "保存资料"}
    assert frozen_avail["state"] == "unknown"
    assert frozen_avail["after"]["present"] is True
    assert frozen_avail["after"]["state"] == "unknown"
    assert frozen_avail["after"]["value"] is None
    assert frozen_avail["after"]["source"] == {"kind": "run", "ref": queued_freeze, "path": "raw_tasks"}
    assert frozen_avail["after"]["reason"] == {"code": "not_recorded", "message": "原保存资料缺少这一项，条件未知。"}
    queued_by_cat = {row["category"]: row for row in top_queued}
    freeze_top = queued_by_cat["freeze"]
    assert freeze_top["state"] == "unknown"
    assert freeze_top["after"]["state"] == "unknown" and freeze_top["after"]["present"] is False
    assert freeze_top["after"]["source"]["path"] == "raw_tasks"
    assert freeze_top["after"]["reason"]["code"] == "not_recorded"
    assert freeze_top["before"]["state"] == "unknown" and freeze_top["before"]["source"]["kind"] == "empty"
    for cat in all_categories - {"freeze"}:
        row = queued_by_cat[cat]
        assert row["after"]["state"] == "known" and row["after"]["present"] is False and row["after"]["reason"] is None

    # 双侧对照（已完成运行 vs 开启默认不重排时段的排队运行）：frozen_members/availability 基准侧 absent/known，排队侧 present=True/unknown/value=None。
    _pair_queued_doc, pair_queued_rows = _read_all_conditions(
        client,
        timeline="run",
        comparison="same_conditions",
        reference_run_ref=run_internal,
        selected_entry_ref="run:" + queued_freeze,
        metric_keys=["makespan_hours"],
    )
    pair_frozen_avail = next(
        row for row in pair_queued_rows
        if row["category"] == "freeze" and row["entity"]["key"] == "frozen_members" and row["field"] == "availability"
    )
    assert pair_frozen_avail["state"] == "unknown"
    assert pair_frozen_avail["before"]["present"] is False and pair_frozen_avail["before"]["state"] == "known"
    assert pair_frozen_avail["before"]["value"] is None and pair_frozen_avail["before"]["reason"] is None
    assert pair_frozen_avail["after"]["present"] is True and pair_frozen_avail["after"]["state"] == "unknown"
    assert pair_frozen_avail["after"]["value"] is None
    assert pair_frozen_avail["after"]["source"] == {"kind": "run", "ref": queued_freeze, "path": "raw_tasks"}
    assert pair_frozen_avail["after"]["reason"] == {"code": "not_recorded", "message": "原保存资料缺少这一项，条件未知。"}

    # 2. 双侧有资料（纯自制 vs 外协+M2/O2+物料到货）：无总族 availability 占位行，且纯自制侧零 unknown/not_recorded。
    doc, pair_rows = _read_all_conditions(
        client,
        timeline="run",
        comparison="same_conditions",
        reference_run_ref=run_internal,
        selected_entry_ref="run:" + run_ext,
        metric_keys=["makespan_hours"],
    )
    assert doc["data"]["comparison"]["conditions"]["summary"]["unknown"] == 0, [
        row for row in pair_rows if row["state"] == "unknown"
    ]
    assert [row for row in pair_rows if row["field"] == "availability"] == []
    # 核验纯自制侧（before）对外部上下文、供应商、物料到货与 M2/O2 日历窗口均为 known/present=False。
    ext_rows = [row for row in pair_rows if row["category"] == "materials_outsource" and row["after"]["present"] and not row["before"]["present"]]
    assert any(row["field"] == "default_days" for row in ext_rows)
    assert any(row["field"] == "sequence" for row in ext_rows)
    assert any(":arrival:" in row["entity"]["key"] for row in ext_rows)
    assert all(row["before"]["state"] == "known" and row["before"]["reason"] is None and row["state"] == "different" for row in ext_rows)

    win_rows = [
        row for row in pair_rows
        if row["category"] == "calendar_downtime" and ":window:" in row["entity"]["key"]
        and row["after"]["present"] and not row["before"]["present"]
    ]
    assert win_rows and all(row["before"]["state"] == "known" and row["before"]["reason"] is None for row in win_rows)

    _res, headers, csv_rows = _export_condition_csv_rows(
        client,
        doc["meta"]["snapshot_ref"],
        timeline="run",
        comparison="same_conditions",
        reference_run_ref=run_internal,
        selected_entry_ref="run:" + run_ext,
        metric_keys=["makespan_hours"],
    )
    state_idx, before_state_idx, before_present_idx = headers.index("对照状态"), headers.index("基准值状态"), headers.index("基准值已保存")
    assert all(row[state_idx] != "unknown" for row in csv_rows)
    assert any(row[before_state_idx] == "known" and row[before_present_idx] == "False" for row in csv_rows)

    # 3. 静态投影 production_conditions 仅管静态 7 类，不把动态窗口 calendar_downtime 混入静态基线。
    from core.services.workbench.history_entries.conditions import production_conditions
    from core.services.workbench.history_entries.conditions_source import ConditionSource

    store = CandidateStore(case.conn)
    with candidate_read_snapshot(case.conn):
        cap1 = store.capture(run_internal)
        p1 = RunPacket(run_internal, cap1, store.generation_facts(cap1), store.receipt(store.run(run_internal)), None, None)
        static_proj, _, _ = production_conditions(ConditionSource(p1))
        assert "calendar_downtime" not in static_proj.families
        assert set(static_proj.category_bases) == all_categories - {"calendar_downtime"}


def test_non_a11_single_sided_condition_csv_skips_conditions_archive_json(history_case, monkeypatch):
    """Non-A #11：单侧选择导出 section=conditions/configurations&format=csv 时不读取运行归档（``CandidateStore.capture``）、
    不做条件与配置对照，正常输出说明 CSV；双侧 CSV 与单侧 XLSX 照常完整输出。"""
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.history import queries as history_queries

    case, refs = history_case, history_case.history_refs
    client = api(case)
    other_run, _ = clone_run(case, "2026-09-12T10:00:00")

    with retained(case.conn):
        for single_params in (
            {"timeline": "run", "reference_run_ref": refs["run_ref"]},
            {"timeline": "run", "selected_entry_ref": "run:" + refs["run_ref"]},
            {"timeline": "run"},
        ):
            snap = read(client, comparison="same_conditions", metric_keys=["overdue_count"], **single_params)["meta"]["snapshot_ref"]
            with monkeypatch.context() as mp:
                mp.setattr(CandidateStore, "capture", lambda *a, **kw: pytest.fail("单侧 CSV 不应读取运行归档"))
                mp.setattr(history_queries, "condition_pair", lambda *a, **kw: pytest.fail("单侧条件 CSV 不应调用 condition_pair"))
                mp.setattr(history_queries, "configuration_pair", lambda *a, **kw: pytest.fail("单侧配置 CSV 不应调用 configuration_pair"))
                for section in ("conditions", "configurations"):
                    res = client.get(
                        BASE + "/export",
                        query_string={
                            **single_params,
                            "comparison": "same_conditions",
                            "metric_keys": "overdue_count",
                            "snapshot_ref": snap,
                            "format": "csv",
                            "section": section,
                        },
                    )
                    assert res.status_code == 200, res.get_data(as_text=True)
                    assert res.headers["X-Workbench-Row-Count"] == "1"
                    parsed = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig"))))
                    rec_idx = parsed[0].index("记录类型")
                    assert len(parsed) == 2 and parsed[1][rec_idx] == "explanation"

        # 单侧 XLSX 照常完整输出（含生产条件、比较范围与数据缺项附表）。
        single_snap = read(
            client, timeline="run", comparison="same_conditions", reference_run_ref=refs["run_ref"], metric_keys=["overdue_count"]
        )["meta"]["snapshot_ref"]
        single_xlsx = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": "same_conditions",
                "reference_run_ref": refs["run_ref"],
                "metric_keys": "overdue_count",
                "snapshot_ref": single_snap,
                "format": "xlsx",
                "section": "conditions",
            },
        )
        assert single_xlsx.status_code == 200, single_xlsx.get_data(as_text=True)
        wb = load_workbook(io.BytesIO(single_xlsx.data), read_only=True, data_only=True)
        try:
            assert wb.sheetnames == ["生产条件", "指标口径", "比较范围", "数据缺项"]
            scope_keys = {row[0] for row in wb["比较范围"].iter_rows(min_row=2, values_only=True)}
            assert "生产条件状态" in scope_keys
            issues = list(wb["数据缺项"].iter_rows(min_row=2, values_only=True))
            assert issues
        finally:
            wb.close()

        # 双侧 CSV 照常完整输出全部 field 行。
        pair_snap = read(
            client,
            timeline="run",
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref="run:" + other_run,
            metric_keys=["overdue_count"],
        )["meta"]["snapshot_ref"]
        pair_res, pair_headers, pair_rows = _export_condition_csv_rows(
            client,
            pair_snap,
            timeline="run",
            comparison="same_conditions",
            reference_run_ref=refs["run_ref"],
            selected_entry_ref="run:" + other_run,
            metric_keys=["overdue_count"],
        )
        rec_idx = pair_headers.index("记录类型")
        assert pair_rows and all(row[rec_idx] == "field" for row in pair_rows)
        assert int(pair_res.headers["X-Workbench-Row-Count"]) == len(pair_rows)


def test_r6_history_presence_downtime_path_and_single_sided_export_explanation(trial_case):
    """R6-A5 / R6-A6 / R6-A8 端到端回归：
    1. R6-A5：正式版试调未记录策略（completed_policy/missing_resource_policy）与未记录 objective 均为 present=False；
    2. R6-A6：停机合并裁剪窗口 source.path 精确指向 ...tables.MachineDowntimes（不含 .start/.end）；
    3. R6-A8：缺对照方导出条件/配置明细在 observed 与 same_conditions 下均输出清晰原因，且不改动总览 conclusion 文案。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.shared.local_datetime import datetime_to_us
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as candidate_adopter
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code, status) "
        "VALUES ('M1', '2026-09-09 10:00:00', '2026-09-09 11:00:00', ?, ?, 'maintenance', 'active')",
        (datetime_to_us(datetime(2026, 9, 9, 10, 0)), datetime_to_us(datetime(2026, 9, 9, 11, 0))),
    )
    case.conn.commit()

    acc = case.accept(key="r6-a568-run-0001", settings=case.settings("B1", start_date="2026-09-09"))
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(acc["run_ref"], admit_claim=nullcontext(True))
    assert executed["state"] in ("complete", "partial"), executed
    run_ref = executed["run_ref"]
    cand_ref = executed["candidates"][0]["candidate_ref"]

    adopter = candidate_adopter(case.conn)
    prev = adopter.preview(cand_ref)
    assert prev["validation"]["can_adopt"] is True, prev
    adopted_plan = adopter.adopt(cand_ref, prev["write_context"]["write_token"], "r6-a568-adopt-cand", INTENT)["data"]["official_plan"]

    saved_trial = saved_scenario(case, {"base": {"plan_ref": adopted_plan["plan_ref"]}}, changed=False, suffix="r6-a568-trial")
    t_adopter = trial_adopter(case.conn)
    t_prev = t_adopter.preview(saved_trial["scenario_ref"])
    assert t_prev["validation"]["can_adopt"] is True, t_prev["validation"]["issues"]
    adopted_trial = t_adopter.adopt(
        saved_trial["scenario_ref"], t_prev["write_context"]["write_token"], "r6-a568-adopt-trial", INTENT
    )
    assert adopted_trial["ok"], adopted_trial
    trial_entry_ref = "adoption:" + adopted_trial["receipt_ref"]

    client = api(case)
    doc, cond_rows = _read_all_conditions(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=run_ref,
        selected_entry_ref=trial_entry_ref,
        metric_keys=["makespan_hours"],
    )

    # R6-A5: 正式版试调未记录策略 + 未记录 objective 均为 present=False, state="unknown", value=None。
    planning = {row["field"]: row for row in cond_rows if row["category"] == "scope" and row["entity"]["key"] == "planning"}
    for field in ("completed_policy", "missing_resource_policy"):
        cell = planning[field]["after"]
        assert cell["present"] is False and cell["state"] == "unknown" and cell["value"] is None
        assert cell["source"] == {"kind": "trial", "ref": saved_trial["scenario_ref"], "path": None}
        assert cell["reason"]["code"] == "not_recorded"
    trial_obj = doc["data"]["comparison"]["objective"]["after"]
    assert trial_obj["present"] is False and trial_obj["state"] == "unknown" and trial_obj["value"] is None
    assert trial_obj["reason"]["code"] == "objective_basis_not_recorded"

    # R6-A6: 停机合并裁剪窗口 source.path 指向 ...tables.MachineDowntimes（无 .start/.end）。
    dt_rows = [
        row for row in cond_rows
        if row["category"] == "calendar_downtime" and ":downtime:" in row["entity"]["key"] and row["field"] in ("start", "end")
    ]
    assert {row["field"] for row in dt_rows} == {"start", "end"}
    for row in dt_rows:
        assert row["before"]["source"]["path"] == "capture.facts.tables.MachineDowntimes"
        assert row["after"]["source"]["path"] == "head.admission.facts.tables.MachineDowntimes"

    # 同步核验双侧条件 CSV 的 R6-A5（所选值已保存=False）与 R6-A6（来源字段无 .start/.end）。
    _csv_res, headers, csv_rows = _export_condition_csv_rows(
        client,
        doc["meta"]["snapshot_ref"],
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=run_ref,
        selected_entry_ref=trial_entry_ref,
        metric_keys=["makespan_hours"],
    )
    field_idx, entity_idx = headers.index("字段"), headers.index("实体编号")
    after_present_idx, after_state_idx = headers.index("所选值已保存"), headers.index("所选值状态")
    before_path_idx, after_path_idx = headers.index("基准来源字段"), headers.index("所选来源字段")
    csv_planning = {row[field_idx]: row for row in csv_rows if row[entity_idx] == "planning"}
    for field in ("completed_policy", "missing_resource_policy"):
        assert csv_planning[field][after_present_idx] == "False"
        assert csv_planning[field][after_state_idx] == "unknown"
    csv_dt = [row for row in csv_rows if ":downtime:" in row[entity_idx]]
    assert csv_dt and all(
        row[before_path_idx] == "capture.facts.tables.MachineDowntimes"
        and row[after_path_idx] == "head.admission.facts.tables.MachineDowntimes"
        for row in csv_dt
    )

    # R6-A8: 缺对照方导出条件/配置明细在 observed（默认）与 same_conditions 下的说明行。
    expected_observed_msg = "查看生产条件和算法配置的逐字段对照，请选择一条历史记录，并指定一个基准运行。"
    expected_same_msg = "同条件对照需要实际历史条目和明确基准运行。"
    for mode, expected_msg in (("observed", expected_observed_msg), ("same_conditions", expected_same_msg)):
        single_doc = read(
            client,
            timeline="run",
            comparison=mode,
            selected_entry_ref="run:" + run_ref,
            metric_keys=["makespan_hours"],
        )
        if mode == "observed":
            assert single_doc["data"]["comparison"]["conclusion"]["message"] == "显示原保存结果的业务走势。"
        snap_ref = single_doc["meta"]["snapshot_ref"]
        for section in ("conditions", "configurations"):
            res = client.get(
                BASE + "/export",
                query_string={
                    "timeline": "run",
                    "comparison": mode,
                    "selected_entry_ref": "run:" + run_ref,
                    "metric_keys": "makespan_hours",
                    "snapshot_ref": snap_ref,
                    "format": "csv",
                    "section": section,
                },
            )
            assert res.status_code == 200, res.get_data(as_text=True)
            parsed = list(csv.reader(io.StringIO(res.data.decode("utf-8-sig"))))
            assert len(parsed) == 2
            assert parsed[1][parsed[0].index("记录类型")] == "explanation"
            assert parsed[1][parsed[0].index("说明")] == expected_msg
        xlsx_res = client.get(
            BASE + "/export",
            query_string={
                "timeline": "run",
                "comparison": mode,
                "selected_entry_ref": "run:" + run_ref,
                "metric_keys": "makespan_hours",
                "snapshot_ref": snap_ref,
                "format": "xlsx",
                "section": "all",
            },
        )
        assert xlsx_res.status_code == 200, xlsx_res.get_data(as_text=True)
        wb = load_workbook(io.BytesIO(xlsx_res.data), read_only=True, data_only=True)
        try:
            for sheet_name in ("生产条件", "算法配置"):
                rows = list(wb[sheet_name].iter_rows(values_only=True))
                assert len(rows) == 2
                assert rows[1][rows[0].index("记录类型")] == "explanation"
                assert rows[1][rows[0].index("说明")] == expected_msg
        finally:
            wb.close()


def test_r7_a9_public_api_objective_and_hold_window_structured_values(trial_case):
    """R7-A9 公开 API 核验：comparison.objective 交付 {name, field_order} 结构化目标（archived_settings 保持标量字符串），
    已有正式计划时 hold_window 交付 {start, end} 或 None 且显式输入 source.path 精确指向 capture.input.hold_window。"""
    from core.models.objective import OBJECTIVE_SPECS, best_score_schema_for_spec
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_support import official

    case = trial_case
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST)
    # 受理前先发布第 1 版正式计划：首版排产没有可保留的原安排，显式时段不生效（见 test_r10_a5_*）。
    official(case)

    case.config(objective="min_overdue")
    explicit_hold = {"start": "2026-09-09T08:00:00", "end": "2026-09-10T08:00:00"}
    acc1 = case.accept(
        key="r7-a9-structured-0001",
        settings={**case.settings("B1", start_date="2026-09-09"), "hold_window": explicit_hold},
    )
    run1 = worker.execute(acc1["run_ref"], admit_claim=nullcontext(True))
    assert run1 is not None and run1["state"] in ("complete", "partial"), run1

    case.config(objective="min_changeover")
    acc2 = case.accept(
        key="r7-a9-structured-0002",
        settings={**case.settings("B1", start_date="2026-09-09"), "hold_window": None},
    )
    run2 = worker.execute(acc2["run_ref"], admit_claim=nullcontext(True))
    assert run2 is not None and run2["state"] in ("complete", "partial"), run2

    client = api(case)
    doc, cond_rows = _read_all_conditions(
        client,
        timeline="run",
        comparison="same_conditions",
        reference_run_ref=run1["run_ref"],
        selected_entry_ref="run:" + run2["run_ref"],
        metric_keys=["makespan_hours"],
    )

    hold_rows = [row for row in cond_rows if row["field"] == "hold_window"]
    assert len(hold_rows) == 1
    hold_row = hold_rows[0]
    assert hold_row["category"] == "freeze" and hold_row["entity"] == {"key": "planning", "label": "本次不重排时段"}
    assert hold_row["state"] == "different"
    assert hold_row["before"]["present"] is True and hold_row["before"]["state"] == "known"
    assert hold_row["before"]["value"] == explicit_hold
    assert hold_row["before"]["source"] == {"kind": "run", "ref": run1["run_ref"], "path": "capture.input.hold_window"}
    assert hold_row["after"]["present"] is True and hold_row["after"]["state"] == "known"
    assert hold_row["after"]["value"] is None
    assert hold_row["after"]["source"] == {"kind": "run", "ref": run2["run_ref"], "path": "capture.input.hold_window"}

    obj_row = doc["data"]["comparison"]["objective"]
    assert obj_row["category"] == "algorithm" and obj_row["entity"] == {"key": "objective", "label": "优化目标"}
    assert obj_row["field"] == "objective" and obj_row["state"] == "different"
    assert obj_row["before"]["present"] is True and obj_row["before"]["state"] == "known"
    assert obj_row["before"]["value"] == {
        "name": "min_overdue",
        "field_order": [item["key"] for item in best_score_schema_for_spec(OBJECTIVE_SPECS["min_overdue"])],
    }
    assert obj_row["after"]["present"] is True and obj_row["after"]["state"] == "known"
    assert obj_row["after"]["value"] == {
        "name": "min_changeover",
        "field_order": [item["key"] for item in best_score_schema_for_spec(OBJECTIVE_SPECS["min_changeover"])],
    }

    archived_obj_rows = [
        row
        for row in doc["data"]["comparison"]["configurations"]["rows"]
        if row["entity"]["key"] == "archived_settings" and row["field"] == "objective"
    ]
    assert len(archived_obj_rows) == 1
    assert archived_obj_rows[0]["before"]["value"] == "min_overdue"
    assert archived_obj_rows[0]["after"]["value"] == "min_changeover"


def test_r10_a5_first_run_hold_window_matches_adopted_trial_conditions(trial_case):
    """首版排产（受理时还没有正式计划）开着默认 3 天不重排时段：设下的时段不生效。候选原样转试调保存并正式采用后，
    运行侧历史条件的 hold_window 与试调保存的同为 None（运行侧出处仍指交付设置），冻结成员两侧同为已知空，
    生产条件判 equal、静态条件指纹一致，相同的 makespan_hours 不再被不重排时段的假差异判成 different_conditions。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    assert case.conn.execute("SELECT COUNT(*) FROM ScheduleHistory").fetchone()[0] == 0
    accepted = case.accept(key="r10-a5-first-run-0001", settings=case.settings("B1", start_date="2026-09-09"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    run_ref, cand_ref = run["run_ref"], run["candidates"][0]["candidate_ref"]
    saved = saved_scenario(case, {"base": {"candidate_ref": cand_ref}}, changed=False, suffix="r10-a5")
    adopter = trial_adopter(case.conn)
    preview = adopter.preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(saved["scenario_ref"], preview["write_context"]["write_token"], "r10-a5-trial-adopt", INTENT)
    assert adopted["ok"], adopted
    adoption_entry_ref = "adoption:" + adopted["receipt_ref"]

    client = api(case)
    doc, rows = _read_all_conditions(
        client,
        timeline="official",
        comparison="same_conditions",
        reference_run_ref=run_ref,
        selected_entry_ref=adoption_entry_ref,
        metric_keys=["makespan_hours"],
    )
    comparison = doc["data"]["comparison"]
    conditions = comparison["conditions"]
    assert conditions["state"] == "equal"
    assert conditions["summary"]["different"] == conditions["summary"]["unknown"] == 0, [
        row for row in rows if row["state"] != "equal"
    ]
    # 冻结成员两侧都已知为空：既无成员行，也无未知占位行。
    freeze_rows = [row for row in rows if row["category"] == "freeze"]
    assert [(row["entity"]["key"], row["field"]) for row in freeze_rows] == [("planning", "hold_window")]
    hold = freeze_rows[0]
    assert hold["state"] == "equal"
    assert hold["before"]["value"] is None and hold["before"]["state"] == "known" and hold["before"]["present"] is True
    assert hold["before"]["source"]["kind"] == "run" and hold["before"]["source"]["ref"] == run_ref
    # 首版运行设下的时段不生效，出处仍指受理时保存的交付设置「锁定近期排程」。
    assert re.fullmatch(r"capture\.facts\.tables\.ScheduleConfig\[\d+\]\.config_value", hold["before"]["source"]["path"])
    assert hold["after"] == {
        "present": True,
        "state": "known",
        "value": None,
        "source": {"kind": "trial", "ref": saved["scenario_ref"], "path": "saved.freeze_policy.hold_window"},
        "reason": None,
    }

    # 两侧持久化的静态条件指纹一致，同条件趋势点也判 equal。
    digests = dict(
        case.conn.execute(
            "SELECT entry_ref, static_condition_digest FROM WorkbenchHistoryEntries WHERE entry_ref IN (?, ?)",
            ("run:" + run_ref, adoption_entry_ref),
        ).fetchall()
    )
    assert digests["run:" + run_ref] is not None and digests[adoption_entry_ref] == digests["run:" + run_ref]
    points = {point["entry_ref"]: point for point in doc["data"]["trend"]["points"]}
    assert points[adoption_entry_ref]["condition_state"] == "equal"

    # 详情两侧的 makespan_hours 相同；生产条件不再挡住对照，余下只差试调未保存优化目标这一项依据。
    selection = doc["data"]["selection"]
    assert selection["reference"]["metrics"]["makespan_hours"]["value"] == selection["entry"]["metrics"]["makespan_hours"]["value"]
    delta = comparison["metric_deltas"]["makespan_hours"]
    assert delta["selected_value"] - delta["reference_value"] == 0
    assert (delta["state"], delta["reason"]["code"]) == ("unavailable", "history_objective_unknown")
    assert comparison["conclusion"]["reason"]["code"] == "history_objective_unknown"
