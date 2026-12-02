"""Archived result identity, semantic comparisons and native complete history files."""

import csv
import io
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import load_workbook

from core.models.workbench_execution import ProductionReport
from core.services.workbench.history import projection as history_projection_mod
from core.services.workbench.history import reading as history_reading_mod
from core.shared.local_datetime import LocalWindow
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
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.history.metric_gate import COVERAGE_FIELDS
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.run.decision import decision_overview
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
        expected = decision_overview(source)
        selected = next(row for row in expected["candidates"] if row["candidate_ref"] == candidate_ref)
        calls, original = [], DecisionResources.metrics

        def metrics(engine, key):
            calls.append(key)
            return original(engine, key)

        from core.models.workbench_decision_history import admit_history_query
        from core.services.workbench.history.metrics import project_history_metrics
        from core.services.workbench.history_entries.catalog import read_history_snapshot_context

        monkeypatch.setattr(DecisionResources, "metrics", metrics)
        all_keys = [row["key"] for row in expected["metric_definitions"]]
        hist_query, bounds = admit_history_query(
            {"metric_keys": all_keys, "range_start": start, "range_end": end},
            strict_json=True,
        )
        assert bounds is not None
        reader = HistoryReader(case.conn, common_window=bounds)
        actual = reader.decision(run_ref, bounds, candidate_ref=candidate_ref, metric_keys=all_keys)
        assert "evaluations" not in actual["candidates"][0]
        assert actual["resource_cohort"] == expected["resource_cohort"]
        actual_public = {
            key: {field: val for field, val in item.items() if field not in COVERAGE_FIELDS}
            for key, item in actual["candidates"][0]["metrics"].items()
        }
        assert actual_public == selected["metrics"]
        assert any(field in item for item in actual["candidates"][0]["metrics"].values() for field in COVERAGE_FIELDS)
        assert actual["candidates"][0]["coverage"]["schedulable"] == selected["coverage"]["schedulable"]
        assert actual["candidates"][0]["coverage"]["delivery"] == selected["coverage"]["delivery"]
        assert set(actual["candidates"][0]["coverage"]["resources"]) == {"machine", "operator"}
        assert calls == [candidate_ref]
        subset = reader.decision(run_ref, bounds, candidate_ref=candidate_ref, metric_keys=["makespan_hours"])
        assert "evaluations" not in subset["candidates"][0]
        assert set(subset["candidates"][0]["metrics"]) == {"makespan_hours"}
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({}, strict_json=True)[0], ["run:" + run_ref]
        )
        descriptor = anchors["run:" + run_ref]
        projected = project_history_metrics(reader, descriptor, hist_query)
        assert {key: item["member_unit"] for key, item in projected["metrics"].items()} == {
            key: item["member_unit"] for key, item in selected["metrics"].items()
        }


def test_saved_trial_frozen_members_are_the_arrangements_its_hold_window_kept(trial_case):
    from core.models.workbench_trial_codec import load_object
    from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
    from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
    from core.services.workbench.history_entries.conditions import production_conditions
    from core.services.workbench.history_entries.conditions_source import ConditionSource
    from core.services.workbench.history_entries.packets import TrialPacket
    from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
    from tests.workbench.plan_catalog_support import insert_schedule_rows
    from tests.workbench.trial_support import create, official, read_draft
    from tests.workbench.trial_support import service as trial_service

    case = trial_case
    # 来源计划按交付设置带两天不重排时段，两道原安排都落在时段里，试调原样保留它们。
    point = case.operation(seq=2, setup_hours=0, unit_hours=0)
    case.config(freeze_window_enabled="yes", freeze_window_days=2)
    intent = official(case)
    insert_schedule_rows(case.conn, 1, [{"op_id": point, "machine_id": "M1", "operator_id": "O1",
                                         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    draft = read_draft(case.conn, create(case, intent)["draft_ref"])
    frozen = {task["operation_ref"] for task in draft["tasks"]
              if [reason["code"] for reason in task["edit_context"]["blocked_reasons"]] == ["task_frozen"]}
    assert len(frozen) == 2
    saved = trial_service(case.conn).save(draft["draft_ref"], {"name": "保留时段"}, draft["write_context"]["write_token"],
                                          "trial-save-frozen-0001")["data"]
    # 保存后每行都只读，冻结成员另记在保存记录里，不靠行的编辑状态推断。
    assert all(task["edit_context"]["blocked_reasons"][0]["code"] == "scenario_readonly" for task in saved["tasks"])
    case.conn.execute("BEGIN")
    with candidate_read_snapshot(case.conn):
        scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
        repo = WorkbenchTrialRepository(case.conn)
        archive = load_object(repo.scenario_header(saved["scenario_ref"])["snapshot_json"])
    case.conn.rollback()
    packet = TrialPacket(saved["scenario_ref"], "scenario:" + saved["scenario_ref"], scenario.saved, scenario.head,
                         scenario.rows, scenario.origin)
    projection = production_conditions(ConditionSource(packet))[0]
    assert {entity for category, entity, field in projection.rows if category == "freeze" and field == "frozen_member"} == frozen
    known, path, origin, _reason = projection.families["frozen_members"]
    assert known is True and projection.source.source(path, origin)["path"] == "saved.frozen_operation_refs"
    assert sorted(archive["snapshot"]["frozen_operation_refs"]) == sorted(frozen)


def test_three_saved_sources_preserve_events_and_result_identity_on_two_timelines(history_case):
    from core.models.workbench_run_receipt import FailedReceipt
    from core.services.workbench.run.terminal import (
        prepare_terminal_without_results,
        record_terminal_without_results,
    )
    from core.shared.refs import new_ref
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case, refs = history_case, history_case.history_refs
    queued = case.accept(key="history-queued-run-0001")["run_ref"]
    failed = case.accept(key="history-failed-run-0001")["run_ref"]
    repo = WorkbenchRunRepository(case.conn)
    repo.claim(failed, new_ref(), "2026-09-10T12:00:01")
    case.conn.commit()
    client, statements = api(case)
    with retained(case.conn):
        running_view = read(client, timeline="run", state="running")["data"]
        assert running_view["totals"] == {"run": 3, "official": 3, "filtered": 1}
        assert len(running_view["entries"]) == 1
        assert running_view["entries"][0]["identity"]["run_ref"] == failed
        assert running_view["entries"][0]["state"] == "running"
        assert running_view["entries"][0]["times"]["started_at"] == "2026-09-10T12:00:01"
    failure = FailedReceipt("failed", {"code": "fixture_saved_failure", "message": "Saved worker failure"}, None)
    entry_digests = prepare_terminal_without_results(case.conn, failed, failure)
    record_terminal_without_results(
        case.conn, repo.head(failed), failure, "2026-09-10T12:00:02", entry_digests=entry_digests
    )
    case.conn.commit()
    statements.clear()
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
        assert runs["totals"] == {"run": 3, "official": 3, "filtered": 1}
        assert official["totals"] == {"run": 3, "official": 3, "filtered": 3}
        assert len(runs["entries"]) == 1 and runs["entries"][0]["identity"]["run_ref"] == refs["run_ref"]
        assert runs["entries"][0]["identity"]["candidate_ref"] == refs["candidate_ref"]
        assert runs["entries"][0]["metrics"]["changed_operation_count"]["value"] == 0
        assert runs["entries"][0]["metrics"]["machine_change_count"]["value"] == 0
        by_ref = {row["entry_ref"]: row for row in official["entries"]}
        for prefix in ("candidate", "second_candidate"):
            event = by_ref["adoption:" + refs[prefix + "_receipt_ref"]]
            assert event["source_kind"] == "candidate_adoption"
            assert event["identity"]["run_ref"] == refs["run_ref"]
            assert event["identity"]["candidate_ref"] == refs["candidate_ref"]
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
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")) for sql in statements)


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
        extract_entry_condition_digests,
        materialize_history_conditions,
    )
    from core.services.workbench.history_entries.conditions_source import ConditionSource
    from core.services.workbench.history_entries.metric_window import history_window_bounds
    from core.services.workbench.history_entries.packets import EmptyComparisonPacket

    case, refs = history_case, history_case.history_refs
    experiment, _ = clone_run(case, "2026-09-11T12:00:00", change_artifact=lambda value: value.update(time_budget_seconds=30))
    changed, _ = clone_run(case, "2026-09-12T12:00:00", change_input=lambda value: value.update(ready_check=False))
    for day in range(13, 25):
        clone_run(case, "2026-09-" + str(day) + "T12:00:00")
    client, _ = api(case)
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
            counts["config_compare"][
                (before_prep["source"].ref, after_prep["source"].ref)
            ] += 1
            return real_compare_configs(before_prep, after_prep)

        with monkeypatch.context() as checks:
            checks.setattr(ConditionSource, "__init__", count_source)
            checks.setattr(condition_module, "production_conditions", count_production)
            checks.setattr(condition_module, "_calendar", count_calendar)
            checks.setattr(condition_module, "_experiments", count_experiments)
            checks.setattr(history_projection_mod, "compare_history_configurations", count_config_compare)
            equal_payload = read(client, **query)
            equal = equal_payload["data"]
            assert len(equal["trend"]["points"]) == 15
            points_by_ref = {pt["entry_ref"]: pt for pt in equal["trend"]["points"]}
            assert points_by_ref["run:" + changed]["condition_state"] == "different"
            assert all(
                pt["condition_state"] == "equal"
                for ref_key, pt in points_by_ref.items()
                if ref_key != "run:" + changed
            )
            # Default 7d window uses precomputed digests in O(1); only the 2 selected pair entries load ConditionSource.
            assert sum(counts["source"].values()) == sum(counts["production"].values()) == sum(counts["experiments"].values()) == 2
            assert sum(counts["config_compare"].values()) == 1
            assert sum(calendar_calls.values()) == 2
            assert set(counts["source"]) == {
                ("run", refs["run_ref"]),
                ("run", experiment),
            }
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
            assert sum(counts["source"].values()) == 14
            # 14d 趋势门禁 0 次额外构造或对比算法配置行，仅选中对照对执行 1 次配置对比且明细完整。
            assert sum(counts["experiments"].values()) == 2
            assert set(counts["experiments"]) == {
                ("run", refs["run_ref"]),
                ("run", experiment),
            }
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
        # 算法实验设置：原保存的排产配置、本次优化策略和预算、实际所选方案的参数与策略参数。
        settings_rows = equal["comparison"]["configurations"]["rows"]
        assert {row["entity"]["key"] for row in settings_rows} == {"archived_settings", "run_options", "chosen", "used_params"}
        assert {row["field"] for row in settings_rows if row["entity"]["key"] == "run_options"} == {
            "primary_objective", "target_objectives", "time_budget_seconds"}
        assert {row["field"] for row in settings_rows if row["entity"]["key"] == "chosen"} == {
            "algo_mode", "objective_name", "time_budget_seconds", "sort_strategy", "dispatch_mode"}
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
        with monkeypatch.context() as checks, TransactionManager(case.conn).transaction():
            checks.setattr(ConditionSource, "__init__", count_source)
            checks.setattr(condition_module, "production_conditions", count_production)
            checks.setattr(condition_module, "_calendar", count_calendar)
            checks.setattr(condition_module, "_experiments", count_experiments)
            reader = HistoryReader(case.conn, common_window=None)
            source = reader.condition_source(packet)
            assert not counts["production"] and not calendar_calls
            side = reader.condition_side(packet, window)
            alias = replace(packet, entry_ref="adoption:same-source")
            assert reader.condition_source(alias) is source
            assert (
                reader.condition_side(
                    alias,
                    LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 16, 0), end_inclusive=False),
                )
                is side
            )
            saved_rows, saved_families = deepcopy(side["conditions"].rows), deepcopy(side["conditions"].families)
            before_side, after_side, cond_analysis = analyze_prepared_history_conditions(side, side)
            materialize_history_conditions(
                before_side, after_side, cond_analysis, condition_page=1, condition_size=20, all_rows=True
            )
            assert side["conditions"].rows == saved_rows and side["conditions"].families == saved_families
            assert side["prepared"]["configurations"] is None and not counts["experiments"]
            other_window = LocalWindow(datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 10, 16, 0), end_inclusive=False)
            other_side = reader.condition_side(packet, other_window)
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
            without_result = replace(packet, candidate=None, raw_tasks=None, entry_ref="run:without-result")
            assert reader.condition_source(without_result) is not source
            assert reader.condition_source(
                EmptyComparisonPacket(reason("reference_required", "请选择明确基准运行。"))
            ) is not reader.condition_source(EmptyComparisonPacket(reason("selection_required", "请选择实际历史条目。")))
        for source, expected_state in (("internal", "unknown"), ("external", "equal")):
            hours = deepcopy(packet)
            operation = next(iter(hours.facts.tables["BatchOperations"].values()))
            if source == "external":
                # 外协工序由 TemplateLineageWriter 写入模板来源上下文，存档随所选工序带上它。
                ext_cols = hours.capture["facts"]["columns"]["BatchExternalContexts"]
                batch_row = hours.facts.tables["Batches"][operation["batch_id"]]
                ext_row = dict.fromkeys(ext_cols)
                ext_row.update(
                    operation_id=operation["id"],
                    part_no=batch_row["part_no"],
                    sequence=operation["seq"],
                    template_operation_id=1,
                    template_status="active",
                    template_operation_ref="t" * 48,
                    origin="template_copy",
                    captured_at="2026-09-09T08:00:00",
                )
                hours.capture["facts"]["tables"]["BatchExternalContexts"] = [
                    [ext_row[col] for col in ext_cols]
                ]
                hours = replace(hours, facts=GenerationFacts(hours.capture))
                operation = hours.facts.tables["BatchOperations"][operation["id"]]
            operation.update(source=source, setup_hours=None, unit_hours=None, ext_days=2)
            compared = compare_conditions(hours, hours, window)
            rows = [row for row in compared["conditions"]["rows"] if row["category"] == "requirements"
                    and row["field"] in ("setup_hours", "unit_hours")]
            assert len(rows) == 2 and all(row["state"] == expected_state for row in rows)
            # 历史目录落库的摘要：静态条件任何一项未知就不给摘要，趋势比较改走完整条件对照。
            _, static_digest, calendar_digest = extract_entry_condition_digests(
                hours, history_window_bounds(hours)
            )
            if source == "internal":
                assert static_digest is None
            else:
                # 外协按保存的周期安排，没有厂内标准工时：两项已知为空，摘要照常给出。
                assert static_digest is not None and calendar_digest is not None
                assert all(row["before"]["state"] == "known" and row["before"]["value"] is None for row in rows)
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
                if name == "SchemaVersion":
                    row[columns.index("version")] += 1
                if name == "ScheduleConfig" and row[columns.index("config_key")] == "priority_weight":
                    row[columns.index("config_value")] = "0.7"
        metadata = replace(packet, capture=metadata_capture, facts=GenerationFacts(metadata_capture),
                           ref="7" * 48, entry_ref="run:" + "7" * 48)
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
        arrival_tables = {"BatchMaterials": [{"id": 1, "batch_id": "B0", "material_id": "M0",
            "required_qty": 1, "available_qty": 1, "ready_status": "yes",
            "reviewed_batch_quantity": None, "quantity_review_required": 0}],
            "BatchMaterialStages": [], "Suppliers": [],
            "BatchMaterialArrivals": [{"requirement_id": 1, "arrival_date": "2026-09-10", "quantity": quantity}
                                     for quantity in (0.1, 0.2, 0.3)]}
        stub: Any = SimpleNamespace(table=lambda name: arrival_tables.get(name), original_table=lambda name: [],
            entity_refs={("material", "M0"): "a" * 48},
            source=lambda path, origin="environment": {"kind": "run", "ref": refs["run_ref"], "path": path})
        original, reversed_rows = _Projection(stub), _Projection(stub)
        _materials(original, {"c" * 48: {"batch_id": "B0"}}, {})
        arrival_tables["BatchMaterialArrivals"].reverse()
        _materials(reversed_rows, {"c" * 48: {"batch_id": "B0"}}, {})
        arrivals = _compare(original, reversed_rows, (("materials_outsource", "物料与外协"),))
        quantity = next(row for row in arrivals["rows"] if row["field"] == "quantity")
        assert quantity["before"]["value"] == quantity["after"]["value"] == 0.6
        assert arrivals["state"] == "equal"

        machine_ref = next(ref for (kind, _key), ref in packet.facts.entity_refs.items() if kind == "machine")
        operator_ref = next(ref for (kind, _key), ref in packet.facts.entity_refs.items() if kind == "operator")

        def packet_with_reports(report_specs, suffix):
            capture = deepcopy(packet.capture)
            specs = [(0, item) if not isinstance(item, tuple) else item for item in report_specs]
            completed_total = sum(int(qty) for qty, _hours in specs)
            target_qty = capture["execution"][0]["target_quantity"]
            op_ref = capture["execution"][0]["operation_ref"]
            capture["execution"][0].update(
                execution_state="partial",
                known_completed_quantity=completed_total,
                remaining_quantity=target_qty - completed_total,
                reports=[
                    ProductionReport(
                        report_ref=f"rep-{suffix}-{idx}",
                        report_no=f"RP-{suffix}-{idx}",
                        operation_ref=op_ref,
                        recorded_against_task_ref="",
                        recorded_against_plan_ref="",
                        source="internal",
                        actual_start="2026-09-09T08:00:00",
                        actual_end="2026-09-09T12:00:00",
                        completed_quantity=qty,
                        effective_processing_hours=hours,
                        actual_machine_ref=machine_ref,
                        actual_operator_ref=operator_ref,
                        remark="",
                        recorded_at="2026-09-09T12:00:00",
                        revision_ref=f"rev-{suffix}-{idx}",
                    ).to_dict()
                    for idx, (qty, hours) in enumerate(specs)
                ],
            )
            return replace(packet, capture=capture, facts=GenerationFacts(capture),
                           ref=suffix * 48, entry_ref="run:" + suffix * 48)

        reordered = compare_conditions(packet_with_reports([1.0, 2.0], "8"), packet_with_reports([2.0, 1.0], "9"), window)
        assert reordered["conditions"]["state"] == "equal"
        hour_rows = [row for row in reordered["conditions"]["rows"] if row["field"] == "effective_processing_hours"]
        assert [(row["state"], row["before"]["value"], row["before"]["source"]["path"], row["after"]["source"]["path"])
                for row in hour_rows] == [
            ("equal", 1.0, "capture.execution[0].reports[0].effective_processing_hours",
             "capture.execution[0].reports[1].effective_processing_hours"),
            ("equal", 2.0, "capture.execution[0].reports[1].effective_processing_hours",
             "capture.execution[0].reports[0].effective_processing_hours"),
        ]

        numeric_equiv = compare_conditions(
            packet_with_reports([(1, 1.0), (1, 2.0)], "4"),
            packet_with_reports([(1.0, 2.0), (1, 1.0)], "5"),
            window,
        )
        assert numeric_equiv["conditions"]["state"] == "equal"
        numeric_equiv_flipped = compare_conditions(
            packet_with_reports([(1, 1.0), (1, 2.0)], "4"),
            packet_with_reports([(1, 2.0), (1.0, 1.0)], "6"),
            window,
        )
        assert numeric_equiv_flipped["conditions"]["state"] == "equal"

        changed_hours = compare_conditions(packet_with_reports([1.0, 2.0], "8"), packet_with_reports([1.0, 3.0], "a"), window)
        assert changed_hours["conditions"]["state"] == "different"
        diff_rows = [row for row in changed_hours["conditions"]["rows"] if row["state"] == "different"]
        assert len(diff_rows) == 1 and diff_rows[0]["field"] == "effective_processing_hours"
        assert diff_rows[0]["before"]["value"] == 2.0 and diff_rows[0]["after"]["value"] == 3.0
        assert diff_rows[0]["before"]["source"]["path"] == "capture.execution[0].reports[1].effective_processing_hours"
        assert diff_rows[0]["after"]["source"]["path"] == "capture.execution[0].reports[1].effective_processing_hours"

        changed_multiplicity = compare_conditions(packet_with_reports([1.0, 1.0], "b"), packet_with_reports([1.0], "c"), window)
        assert changed_multiplicity["conditions"]["state"] == "different"
        extra_rows = [row for row in changed_multiplicity["conditions"]["rows"] if row["state"] == "different"]
        assert len(extra_rows) == 6
        assert all(row["before"]["present"] is True and row["after"]["present"] is False for row in extra_rows)
        assert all(row["before"]["source"]["path"] == f"capture.execution[0].reports[1].{row['field']}" for row in extra_rows)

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
                          ref="d" * 48, entry_ref="run:" + "d" * 48)
        m1_ref, o1_ref = packet.facts.entity_refs[("machine", "M1")], packet.facts.entity_refs[("operator", "O1")]
        cleared_rows = [row for row in compare_conditions(packet, cleared, window)["conditions"]["rows"]
                        if row["category"] == "resource_qualifications" and row["entity"]["key"].startswith(m1_ref + ":")]
        [work_type] = [row for row in cleared_rows if row["field"] == "work_type_ref"]
        assert work_type["state"] == "different" and work_type["after"]["present"] is False
        authorization = {row["field"]: row for row in cleared_rows if row["entity"]["key"] == m1_ref + ":operator:" + o1_ref}
        assert set(authorization) == {"authorization", "is_primary", "skill_rank"}
        assert all(row["state"] == "equal" and row["after"]["present"] is True for row in authorization.values())
        assert authorization["authorization"]["after"]["value"] is True


def test_shared_resource_window_uses_saved_capacity_and_keeps_missing_capacity_unknown(history_case):
    from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
    from core.services.workbench.history.metrics import _trial
    from core.services.workbench.history_entries.conditions_source import ConditionSource
    from core.services.workbench.history_entries.packets import TrialPacket
    from tests.workbench.trial_support import change, create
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
    client, _ = api(case)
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
        assert trial["metrics"]["makespan_hours"]["source"]["path"] == "draft_rows.current"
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
    case.conn.execute("UPDATE BatchOperations SET unit_hours=? WHERE id=?", (1 / 3, case.op_id))
    second = case.operation(seq=2, op_type_id="T2", op_type_name="Drilling", unit_hours=1 / 3)
    case.plan(5, [case.op_id, second], end="2026-09-09T09:00:00")
    update_schedule_rows(
        case.conn, 5, where="op_id = ?", params=(second,), start_time="2026-09-09T09:00:00", end_time="2026-09-09T10:00:00"
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(5)}}, key="history-windowed-switch-create")
    draft = change(case, draft, task=0, start="2026-09-09T08:00:00", key="history-windowed-switch-first")["data"]
    draft = change(case, draft, task=1, start="2026-09-09T09:00:00", key="history-windowed-switch-second")["data"]
    published = trial_service(case.conn).save(draft["draft_ref"], {"name": "Saved windowed switches"},
        draft["write_context"]["write_token"], "history-windowed-switch-save")["data"]
    scenario = load_verified_scenario(case.conn, published["scenario_ref"])
    saved = scenario.saved
    packet = TrialPacket(saved["scenario_ref"], "scenario:" + saved["scenario_ref"], saved, scenario.head, scenario.rows,
                         scenario.origin)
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
    assert all(planning[field]["before"]["reason"]["code"] == "not_recorded" for field in ("missing_resource_policy", "completed_policy"))
    assert planning["material_strategy"]["before"]["value"] == "strict"
    from core.models.workbench_plan_scope import parse_local_time

    reader = SimpleNamespace(condition_source=ConditionSource)
    both = sorted(operation_ref(case, op_id) for op_id in (case.op_id, second))
    for start, end, expected, members in (("2026-09-09T08:00:00", "2026-09-09T10:00:00", 1, both),
                                          ("2026-09-10T00:00:00", "2026-09-11T00:00:00", 0, [])):
        bounds = LocalWindow(parse_local_time(start), parse_local_time(end), end_inclusive=False)
        metrics, _, _ = _trial(
            packet,
            {"start": start, "end": end, "cohort": {}},
            bounds,
            reader=reader,
            metric_keys=("type_changeover_count",),
        )
        count = metrics["type_changeover_count"]
        assert count["value"] == expected and count["state"] == "complete"
        assert count["scope"] == "fixed_changeover_window" and count["member_unit"] == "operation"
        assert count["covered_operation_refs"] == members and count["total_count"] == len(members)

    from core.services.workbench.history import metrics as history_metrics
    from core.services.workbench.trial import preparation as trial_preparation

    changeover_sides = Counter()
    original_changeover = trial_preparation.project_changeover_events

    def count_changeover_side(*args, **kwargs):
        changeover_sides["calls"] += 1
        return original_changeover(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            history_metrics,
            "project_completion_summary",
            lambda *_: pytest.fail("Unrequested completion count metrics must not run completion summary"),
        )
        patch.setattr(trial_preparation, "project_changeover_events", count_changeover_side)
        scoped_bounds = LocalWindow(
            parse_local_time("2026-09-09T08:00:00"),
            parse_local_time("2026-09-09T10:00:00"),
            end_inclusive=False,
        )
        scoped_metrics, _, _ = _trial(
            packet,
            {"start": "2026-09-09T08:00:00", "end": "2026-09-09T10:00:00", "cohort": {}},
            scoped_bounds,
            reader=reader,
            metric_keys=["type_changeover_count", "makespan_hours"],
        )
        assert scoped_metrics["type_changeover_count"]["value"] == 1
        assert changeover_sides["calls"] == 1


def test_changeover_members_and_export_follow_the_window_not_the_whole_arrangement(history_case):
    """Each adopted run and trial counts the operations whose machine time starts in the window, read or exported."""
    case = history_case
    client, _ = api(case)
    operation = operation_ref(case, case.op_id)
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
                expected_path = "saved.tasks" if entry["source_kind"] == "trial_adoption" else "raw_tasks"
                assert count["source"]["path"] == expected_path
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
        assert metric_rows == {
            entry["entry_ref"]: ("saved.tasks" if entry["source_kind"] == "trial_adoption" else "raw_tasks")
            for entry in entries
        }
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
    client, _ = api(case)
    query = {"timeline": "run", "date_from": "2026-09-13", "date_to": "2026-09-13", "state": "complete", "order": "asc",
             "metric_keys": ["overdue_count", "makespan_hours", "machine_utilization_ratio"]}
    with retained(case.conn):
        initial = read(client, **query)
        assert initial["data"]["page"]["total"] == 51
        query["snapshot_ref"] = initial["meta"]["snapshot_ref"]
        entries = {}
        for size, lengths in ((20, [20, 20, 11]), (50, [50, 1])):
            rows = []
            for page, length in enumerate(lengths, 1):
                result = read(client, **dict(query, page=page, size=size))["data"]
                assert len(result["entries"]) == length and result["page"]["total"] == 51
                rows.extend(row["entry_ref"] for row in result["entries"])
                for row in result["entries"]:
                    if row["entry_ref"] in entries:
                        assert row["label"] == entries[row["entry_ref"]]["label"]
                entries.update((row["entry_ref"], row) for row in result["entries"])
            assert rows == expected and outside not in rows and len(set(rows)) == 51
        assert entries[expected[0]]["label"] == "第2次运行"
        assert entries[expected[-1]]["label"] == "第52次运行"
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
    client, _ = api(history_case)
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
    case.batch("B2")
    op_b = case.operation("B2", machine_id="M1", operator_id="O1")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()

    adopter = service(case.conn)
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    store = CandidateStore(case.conn)

    def run_and_get(key, *batches, start_date="2026-09-09"):
        accepted = case.accept(key=key, settings=case.settings(*batches, start_date=start_date))
        return worker.execute(accepted["run_ref"], admit_claim=nullcontext(True))

    r_v1 = run_and_get("hist-outside-run-v1", "B1", "B2", start_date="2026-09-09")
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "hist-outside-adopt-v1", INTENT)["data"]["official_plan"]

    saved_report = case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )["data"]["rows"][0]

    # 1. B1 在 v1 内报齐 08:00-10:00；第一次排 B2（09-09）：范围外已完工 B1 占 08:00-10:00，B2 排到 10:00。
    run_before = run_and_get("hist-outside-run-before", "B2", start_date="2026-09-09")
    with store.snapshot():
        task_before = next(row for row in store.tasks(run_before["candidates"][0]["candidate_ref"]) if row["op_id"] == op_b)
    assert task_before["start_time"] == datetime(2026, 9, 9, 10, 0)

    # 更正 B1 报工完工时刻为 12:00 后再次排 B2（其余条件完全不变）：B2 被推迟到 12:00。
    case.command(
        "correct",
        saved_report["report_ref"],
        {
            "original_revision_ref": saved_report["revision_ref"],
            "actual_end": "2026-09-09T12:00:00",
            "effective_processing_hours": 4.0,
            "reason": "核对完工时间",
        },
    )
    run_after = run_and_get("hist-outside-run-after", "B2", start_date="2026-09-09")
    with store.snapshot():
        task_after = next(row for row in store.tasks(run_after["candidates"][0]["candidate_ref"]) if row["op_id"] == op_b)
    assert task_after["start_time"] == datetime(2026, 9, 9, 12, 0)

    client, _ = api(case)
    ref_after = "run:" + run_after["run_ref"]
    compared = read(
        client,
        comparison="same_conditions",
        reference_run_ref=run_before["run_ref"],
        selected_entry_ref=ref_after,
        metric_keys=["makespan_hours"],
    )["data"]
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
    with store.snapshot():
        task_exited = next(row for row in store.tasks(run_exited["candidates"][0]["candidate_ref"]) if row["op_id"] == op_b)
    assert task_exited["start_time"] == datetime(2026, 9, 9, 12, 0)
    exited_compared = read(
        client,
        comparison="same_conditions",
        reference_run_ref=run_before["run_ref"],
        selected_entry_ref="run:" + run_exited["run_ref"],
        metric_keys=["makespan_hours"],
    )["data"]
    assert any(
        row["category"] == "execution_baseline"
        and row["field"] == "actual_end"
        and row["before"]["value"] == "2026-09-09T10:00:00"
        and row["after"]["value"] == "2026-09-09T12:00:00"
        for row in exited_compared["comparison"]["conditions"]["rows"]
    )


def test_trial_adoption_with_outside_zero_hour_point_event_matches_candidate_conditions(trial_case):
    """范围外存在真零工时已完工点事件时，候选与其试调采用归档一致，历史条件与静态指纹均判定一致。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.conn.execute(
        "UPDATE BatchOperations SET setup_hours=0, unit_hours=0, machine_id='M1', operator_id='O1' WHERE id=?",
        (case.op_id,),
    )
    case.batch("B2")
    case.operation("B2", machine_id="M1", operator_id="O1", unit_hours=1.0)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
    adopter = service(case.conn)

    # 1. 发布 v1（含 B1 真零工时点工序与 B2），对 B1 登记 2026-09-09T10:00:00 零时长完工点报工。
    r_v1 = worker.execute(case.accept(key="hist-point-v1-0001", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"], admit_claim=nullcontext(True))
    cand_v1 = r_v1["candidates"][0]["candidate_ref"]
    prev_v1 = adopter.preview(cand_v1)
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(cand_v1, prev_v1["write_context"]["write_token"], "hist-point-adopt-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=0.0,
        ),
    )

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

    client, _ = api(case)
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


def test_trial_adoption_with_selected_closed_out_batch_matches_candidate_conditions(trial_case):
    """同选排产起日前已结案的 B1 与活跃 B2 时，候选运行与原样转试调采用的条件摘要、静态指纹与完成度指标完全一致。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = trial_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", machine_id="M1", operator_id="O1", unit_hours=1.0)
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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

    client, _ = api(case)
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
    from core.services.workbench.history.metrics import project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context

    op_keys = list(expected_values)
    hist_query, _ = admit_history_query({"metric_keys": op_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(
            case.conn, hist_query, [run_entry_ref, adoption_entry_ref]
        )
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
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.run.terminal import (
        prepare_terminal_without_results,
        record_terminal_without_results,
    )
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.shared.refs import new_ref
    from data.repositories.workbench_run_repo import WorkbenchRunRepository
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    # B1 在 09-09 整批完工结案；B2 有两道工序，其中 op2 缺料（stage 策略下待料暂缓）。
    case.batch("B2", quantity=2, due_date="2026-09-20")
    op_b2_ready = case.operation("B2", seq=1, unit_hours=0.5, machine_id="M1", operator_id="O1")
    op_b2_wait = case.operation("B2", seq=2, unit_hours=0.5, machine_id="M1", operator_id="O1")
    case.conn.commit()

    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op_b2_wait),
    )
    case.conn.commit()

    stage_settings = case.settings(
        "B1",
        "B2",
        start_date="2026-09-10",
        material_strategy="stage",
        ready_check=True,
    )
    queued_ref = case.accept(key="hist-frozen-queued-01", settings=stage_settings)["run_ref"]
    failed_ref = case.accept(key="hist-frozen-failed-01", settings=stage_settings)["run_ref"]
    repo = WorkbenchRunRepository(case.conn)
    repo.claim(failed_ref, new_ref(), "2026-09-10T08:00:01")
    case.conn.commit()
    failed_head = repo.head(failed_ref)
    assert failed_head is not None
    failure = FailedReceipt("failed", {"code": "fixture_failed", "message": "Simulated worker failure"}, None)
    entry_digests = prepare_terminal_without_results(case.conn, failed_ref, failure)
    record_terminal_without_results(
        case.conn, failed_head, failure, "2026-09-10T08:00:02", entry_digests=entry_digests
    )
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
    client, _ = api(case)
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
    from core.services.workbench.history.metrics import project_history_metrics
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
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES ('S1','外协厂1',1)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('P1',1,'EXT','外协','external','S1',1)"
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
        ext_days=1.0,
        setup_hours=None,
        unit_hours=None,
    )
    case.operation("B1", seq=3, machine_id="M1", operator_id="O1", setup_hours=1.0, unit_hours=0.0)
    case.conn.commit()

    first = case.accept(key="hist-res-cov-run-1", settings=case.settings("B1", "B2", start_date=day))
    first_res = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
    case.operation("B1", seq=2, machine_id="M3", operator_id="O3", setup_hours=0.0, unit_hours=0.0)
    case.conn.commit()
    second = case.accept(
        key="hist-res-cov-run-2",
        settings=case.settings("B1", "B2", start_date=day, completed_policy="preserve_actuals"),
    )
    second_res = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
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
        projected = project_history_metrics(reader, anchors["run:" + run_ref], hist_query)
    assert projected["metrics"]["machine_used_count"]["covered_resource_refs"] == sorted([m1, m2])
    assert projected["metrics"]["operator_used_count"]["covered_resource_refs"] == sorted([o1, o2])
    assert m3 not in projected["metrics"]["machine_used_count"]["covered_resource_refs"]
    assert o3 not in projected["metrics"]["operator_used_count"]["covered_resource_refs"]

    # OD-21：命中排产默认窗口查询 saved_schedule_resources 指标直接复用落盘 full_candidate.resources，零读取 arrangements_json。
    import json

    sql_log = []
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
        case.conn.set_trace_callback(sql_log.append)
        try:
            default_projected = project_history_metrics(
                reader,
                anchors["run:" + run_ref],
                default_query,
            )
        finally:
            case.conn.set_trace_callback(None)
    assert not any("arrangements_json" in sql for sql in sql_log)
    assert default_projected["metrics"]["machine_used_count"]["covered_resource_refs"] == sorted([m1, m2])
    assert default_projected["metrics"]["operator_used_count"]["covered_resource_refs"] == sorted([o1, o2])


def test_trial_adopted_unchanged_candidate_with_deferred_material_ops_compares_comparable_zero(candidate_case):
    """M7：含待料工序的候选原样转试调采用后，6 项工序计数指标统一为 full_admission、覆盖活跃工序、对比 comparable 且差值为 0。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_adoption_support import INTENT, saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = candidate_case
    case.batch("B2", quantity=2, due_date="2026-09-20")
    case.operation("B2", seq=1, unit_hours=0.5, machine_id="M1", operator_id="O1")
    op_b2_wait = case.operation("B2", seq=2, unit_hours=0.5, machine_id="M1", operator_id="O1")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT-M7','缺料钢材','件')")
    req_id = case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) VALUES ('B2','MAT-M7',2,0,'no',2,0)"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO BatchMaterialStages(requirement_id,operation_id) VALUES (?,?)",
        (req_id, op_b2_wait),
    )
    case.conn.commit()

    stage_settings = case.settings(
        "B1",
        "B2",
        start_date="2026-09-10",
        material_strategy="stage",
        ready_check=True,
    )
    worker = WorkbenchRunWorker(case.conn, clock=datetime.now)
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

    client, _ = api(case)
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
    from core.services.workbench.history.metrics import project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context

    run_entry_ref = "run:" + r_cand["run_ref"]
    adoption_entry_ref = "adoption:" + adopted["receipt_ref"]
    hist_query, _ = admit_history_query({"metric_keys": op_count_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(
            case.conn, hist_query, [run_entry_ref, adoption_entry_ref]
        )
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
    from core.services.workbench.history.metrics import project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_adoption_support import INTENT, saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adopter

    case = candidate_case
    run_ref, cand_refs = compute_two_objectives(case)
    run_ref_2 = (
        WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
            case.accept(key="hist-major5-second-run-01", settings=case.settings("B1", "B2", "B3", "B4"))["run_ref"],
            admit_claim=nullcontext(True),
        )["run_ref"]
        if not use_recommended
        else None
    )
    client, _ = api(case)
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

    # 1. 公开 HTTP 读取校验：条件一致、公开暴露 comparison_baseline 永久引用、试调稳定性指标来源路径为 draft_rows.current。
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
    # 试调没有自己评分的候选：评分依据指向试调来源的候选档案，记为未记录。
    trial_objective = compared["comparison"]["objective"]["after"]
    assert trial_objective["source"] == {"kind": "trial", "ref": saved["scenario_ref"], "path": "candidate.artifact"}
    assert trial_objective["reason"]["code"] == "objective_basis_not_recorded"
    for key in op_count_keys[4:]:
        assert compared["selection"]["entry"]["metrics"][key]["comparison_baseline"] == "candidate:" + chosen_ref
        assert compared["selection"]["reference"]["metrics"][key]["comparison_baseline"] == "candidate:" + recommended_ref
        assert compared["selection"]["entry"]["metrics"][key]["source"]["path"] == "draft_rows.current"
    for key in op_count_keys[:4]:
        assert "comparison_baseline" not in compared["selection"]["entry"]["metrics"][key]

    # 2. 门禁核对：非推荐候选试调前 4 项 comparable 差值 0、后 2 项因对照基准不同返 different_coverage；推荐候选试调 6 项全 comparable 差值 0。
    hist_query, _ = admit_history_query({"metric_keys": op_count_keys}, strict_json=True)
    by_metric = {row["key"]: row for row in metric_definitions()}
    with TransactionManager(case.conn).transaction():
        hist_reader = HistoryReader(case.conn, common_window=None)
        _, _, anchors = read_history_snapshot_context(case.conn, hist_query, [run_entry_ref, trial_entry_ref])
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
        observed_runs = read(
            client,
            timeline="run",
            comparison="observed",
            order="asc",
            metric_keys=op_count_keys,
        )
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
            xlsx_baselines = {
                (row[xe_col], row[xk_col]): row[xb_col]
                for row in native[1:]
                if row[xt_col] == "指标值"
            }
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


def test_history_resource_window_rejects_noncanonical_subsecond_timestamps(history_case):
    """R6-MIN03：决策历史资源共同窗口与主决策窗口统一走 parse_local_time，拒绝 .1 与 .000000。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_decision_history import admit_history_query

    client, _ = api(history_case)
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
    client, _ = api(history_case)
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
        window = orig_resolve(
            bounds, common_window=common_window, resource_window_days=resource_window_days
        )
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
