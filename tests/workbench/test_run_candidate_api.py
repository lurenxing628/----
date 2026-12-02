"""Real full Flask app integration plus terminal catalog and snapshot boundaries."""

import json
import sqlite3
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest
from flask import Blueprint

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_analysis import operation_metrics
from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.facts.candidate_artifact import ARTIFACT_FIELDS
from core.services.workbench.facts.candidate_projection import (
    algorithm_facts,
    business_candidate_fields,
)
from core.services.workbench.facts.candidate_tasks import scope_workspace_tasks
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.decision_queries import normalize_filters, read_decision_details
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.excel_templates import point_env_at_shared
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives, read, state
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.trial_adoption_support import saved_scenario
from tests.workbench.trial_adoption_support import service as trial_adopter
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.read_cache import get_read_cache
from web.routes.workbench.run_candidate_baseline import register_run_candidate_baseline_routes
from web.routes.workbench.run_candidates import register_run_candidate_routes


def test_full_app_explicit_registration_only_temporary_connections(candidate_case, tmp_path, monkeypatch):
    case = candidate_case
    run_ref, refs = compute(case)
    for key, path in (("APS_DB_PATH", case.path), ("APS_LOG_DIR", tmp_path / "logs"), ("APS_BACKUP_DIR", tmp_path / "backups")):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("APS_ENV", "development")
    point_env_at_shared(monkeypatch)
    original = sqlite3.connect
    connections = []

    def guarded(path, *args, **kwargs):
        value = url2pathname(urlsplit(str(path)).path) if str(path).startswith("file:") else str(path)
        assert value == ":memory:" or Path(value).resolve() == case.path.resolve(), "Unexpected nonfixture SQLite path"
        connections.append(value)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", guarded)
    from web.bootstrap.entrypoint import create_app
    app = create_app()
    bp = Blueprint("bl_full_app_candidates", __name__)
    register_run_candidate_routes(bp)
    app.register_blueprint(bp)
    client = app.test_client()
    before = state(case.conn)
    catalog = read(client, "/runs/" + run_ref + "/candidates")
    assert catalog["data"]["candidate_count"] == len(refs)
    expected_scope_keys = {
        "scheduled_operation_count", "complete_batch_count", "objective_scope", "components_known", "is_complete",
    }
    for item in catalog["data"]["candidates"]:
        for evaluation in item["evaluations"].values():
            scope = evaluation["scoring_scope"]
            assert set(scope) == expected_scope_keys
            assert type(scope["scheduled_operation_count"]) is int and type(scope["complete_batch_count"]) is int
    result = read(client, "/candidates/" + refs[0])
    generation = result["data"]["generation"]
    assert generation["baseline"] == {"baseline_ref": None, "version": None, "kind": "admission_official",
                                      "captured_at": generation["accepted_at"], "captured_task_count": 0}
    artifact = json.loads(case.conn.execute("SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=?", (refs[0],)).fetchone()[0])
    assert set(artifact) == set(ARTIFACT_FIELDS)
    assert artifact["validated_payload"] == {"scheduled_op_ids": [case.op_id]}
    assert artifact["metrics"]["completion"]["objective_scope"] == "all_batches"
    assert 1 <= len(refs) <= 3
    assert generation["algorithm"] == algorithm_facts(artifact, business_fields=business_candidate_fields(artifact))
    assert generation["algorithm"]["target_objectives"] == artifact["target_objectives"]
    assert list(artifact["evaluations"]) != artifact["target_objectives"]
    assert all(set(ev["scoring_scope"]) == expected_scope_keys for ev in generation["algorithm"]["evaluations"].values())
    analysis_res = client.get(BASE + "/candidates/" + refs[0] + "/analysis")
    assert analysis_res.status_code == 200, analysis_res.get_data(as_text=True)
    analysis = analysis_res.get_json()["data"]
    assert "batch_refs" not in analysis and analysis["batch_count"] == 1
    assert set(analysis["operations"]) == {"operation_count", "changed_operation_refs"}
    assert analysis["operations"]["operation_count"] == 1
    token = result["meta"]["snapshot_ref"]
    import csv
    import io

    from openpyxl import load_workbook

    from core.services.workbench.facts import candidate_read_source
    from core.services.workbench.run import candidate_export
    from core.services.workbench.run import candidates as run_candidates_service
    from web.routes.workbench import run_candidates

    with monkeypatch.context() as patch:
        patch.setattr(run_candidates, "candidate_response", lambda *_: pytest.fail("Downloads must not rehearse a discarded JSON envelope"))
        patch.setattr(
            candidate_read_source,
            "candidate_operation_effort_projection",
            lambda *_: pytest.fail("Candidate export must not project operation effort"),
        )
        patch.setattr(
            candidate_read_source,
            "candidate_gantt_graph",
            lambda *_, **__: pytest.fail("Candidate export must not build gantt graph"),
        )
        patch.setattr(
            run_candidates_service,
            "candidate_delivery_risks",
            lambda *_: pytest.fail("Candidate export must not compute delivery risks"),
        )
        for fmt in ("csv", "xlsx"):
            response = client.get(BASE + "/candidates/" + refs[0] + "/export", query_string={"format": fmt, "snapshot_ref": token})
            assert response.status_code == 200 and response.headers["X-Workbench-Task-Count"] == "1"
            if fmt == "csv":
                csv_size = len(response.data)
                (row,), mark = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig")))), "'"
            else:
                xlsx_size = len(response.data)
                book = load_workbook(io.BytesIO(response.data), read_only=True)
                header, values = list(book.worksheets[0].iter_rows(values_only=True))
                book.close()
                row, mark = dict(zip(header, values)), ""
            # 两种格式同一行：时刻写空格分隔，没有数据缺项写“无”，候选方案状态写页面候选状态的词
            # （WorkbenchTerms.candidate_statuses；CSV 文本照旧加一撇，XLSX 是文本格）。
            task = result["data"]["tasks"][0]
            assert result["data"]["candidate"]["status"] == "completed"
            assert (row["排产时间"], row["读取时间"], row["安排开始"], row["安排结束"], row["数据缺项"], row["候选方案状态"]) == tuple(
                mark + text for text in (generation["accepted_at"].replace("T", " "), result["meta"]["as_of"].replace("T", " "),
                                         task["start"].replace("T", " "), task["end"].replace("T", " "), "无", "计算完成"))
        patch.setattr(candidate_export, "MAX_RESPONSE_BYTES", csv_size - 1)
        oversized = client.get(BASE + "/candidates/" + refs[0] + "/export", query_string={"format": "csv", "snapshot_ref": token})
        assert oversized.status_code == 413 and oversized.get_json()["error"]["code"] == "candidate_capacity_exceeded"
        patch.setattr(candidate_export, "MAX_RESPONSE_BYTES", xlsx_size - 1)
        oversized_xlsx = client.get(BASE + "/candidates/" + refs[0] + "/export", query_string={"format": "xlsx", "snapshot_ref": token})
        assert oversized_xlsx.status_code == 413 and oversized_xlsx.get_json()["error"]["code"] == "candidate_capacity_exceeded"
    assert state(case.conn) == before
    assert connections and str(case.path) in connections
    assert client.post(BASE + "/candidates/" + refs[0]).status_code == 405


@pytest.mark.parametrize("adoption_source", ["candidate", "trial_candidate", "trial_plan"])
def test_adopted_external_supplier_uses_original_lineage_and_null_resources_are_known(trial_case, adoption_source):
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT','Heat treatment','external')")
    case.conn.executemany("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES (?,?,2)",
                         (("XS1", "Original supplier"), ("XS2", "Second supplier")))
    case.conn.executemany("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'XT')", (("XS1",), ("XS2",)))
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
                      "VALUES ('P1',2,'XT','Heat treatment','external','XS1',2)")
    external = case.operation(seq=2, op_type_id="XT", op_type_name="Heat treatment", source="external",
                              supplier_id="XS1", ext_days=2, machine_id=None, operator_id=None)
    case.conn.commit()

    def run(key):
        accepted = case.accept(key=key)
        result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
        assert result["state"] == "complete", result
        return result["candidates"][0]["candidate_ref"]

    original = run("supplier-original-run-0001")
    first, _ = read_candidate_analysis(case.conn, original, bind_snapshot=lambda scope, state: state)
    assert "batch_refs" not in first and first["batch_count"] == 1
    # 首次排产没有正式计划：与决策矩阵同一未知态，新排工序不算调整、换设备也不是 0。
    operations = first["operations"]
    assert operations == {"operation_count": 2, "changed_operation_refs": []}
    for key in ("changed_operation_count", "machine_change_count"):
        change = first["metrics"][key]
        assert (change["value"], change["known_subtotal"], change["unknown_count"], change["total_count"]) == (None, None, 2, 2)
        assert change["state"] == "unavailable" and change["reason"]["code"] == "no_admission_baseline"
    assert first["before_metrics"]["overdue_count"]["reason"]["code"] == "no_admission_baseline"
    base = {"candidate_ref": original}
    if adoption_source != "trial_candidate":
        adopter = service(case.conn)
        preview = adopter.preview(original)
        adopted = adopter.adopt(original, preview["write_context"]["write_token"], "supplier-adoption-0001", INTENT)
        assert adopted["ok"], adopted
        base = {"plan_ref": adopted["data"]["official_plan"]["plan_ref"]}
    if adoption_source.startswith("trial"):
        saved = saved_scenario(case, {"base": base}, changed=False, suffix="supplier")
        adopter = trial_adopter(case.conn)
        preview = adopter.preview(saved["scenario_ref"])
        adopted = adopter.adopt(saved["scenario_ref"], preview["write_context"]["write_token"], "supplier-trial-adoption", INTENT)
        assert adopted["ok"], adopted
    unchanged = run("supplier-unchanged-run-0002")
    comparison, _ = read_candidate_analysis(case.conn, unchanged, bind_snapshot=lambda scope, state: state)
    assert comparison["metrics"]["changed_operation_count"]["value"] == 0
    assert comparison["metrics"]["machine_change_count"]["value"] == 0

    case.conn.execute("UPDATE Suppliers SET name='Renamed today' WHERE supplier_id='XS1'")
    case.conn.execute("UPDATE BatchOperations SET supplier_id='XS2' WHERE id=?", (external,))
    case.conn.commit()
    changed = run("supplier-changed-run-0003")
    baseline, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(RunCandidateBaselineScope(changed), bind_snapshot=lambda scope, state: state)
    row = next(item for item in baseline["comparisons"] if item["candidate"]["source"] == "external")
    assert row["baseline_segment"]["source"] == "external"
    assert row["baseline_segment"]["supplier"] == {"ref": case.ref("supplier", "XS1"), "label": "Original supplier"}
    assert row["candidate"]["supplier"] == {"ref": case.ref("supplier", "XS2"), "label": "Second supplier"}
    assert row["delta"]["supplier_changed"] is True
    assert row["delta"]["machine_changed"] is False and row["delta"]["operator_changed"] is False
    comparison, _ = read_candidate_analysis(case.conn, changed, bind_snapshot=lambda scope, state: state)
    assert comparison["metrics"]["changed_operation_count"]["value"] == 1
    assert comparison["metrics"]["machine_change_count"]["value"] == 0
    # 决策明细的保存比较同一口径：换供应商是这道外协工序唯一的调整，不算换设备。
    run_ref = case.conn.execute("SELECT run_ref FROM WorkbenchRunCandidates WHERE candidate_ref=?", (changed,)).fetchone()[0]
    details, _ = read_decision_details(
        case.conn,
        run_ref,
        "operations",
        bind_snapshot=lambda scope, state: state,
        filters=normalize_filters("operations"),
        admitted_query=admit_decision_query(selected_candidate_ref=changed, comparison_mode="admission_official"),
    )
    external_change = next(item for item in details["items"] if item["after"]["source"] == "external")
    assert external_change["change_kinds"] == ["supplier_changed"] and external_change["supplier_changed"] is True
    changes = details["summary"]["operation_changes"]
    assert changes["changed_operation_count"]["value"] == 1 and changes["machine_change_count"]["value"] == 0


def test_added_removed_and_absent_arrangements_are_known_without_counting_machine_reassignment():
    segment = {"row_ref": "original", "start": "2026-09-09T08:00:00", "end": "2026-09-09T09:00:00",
               "source": "internal", "machine": None, "operator": None, "supplier": None,
               "elapsed_hours": 1, "effective_processing_hours": None}
    rows = [{"operation_ref": ref, "batch_ref": "batch", "selected_at_admission": True,
             "comparison_available": False, "status": status, "baseline_segment": baseline_segment}
            for ref, status, baseline_segment in (("added", "newly_scheduled", None), ("removed", "unscheduled", segment),
                                                   ("absent", "unscheduled", None))]
    metrics, operations = operation_metrics(rows)
    assert metrics["changed_operation_count"]["value"] == 2
    assert metrics["machine_change_count"]["value"] == 0
    assert operations == {"operation_count": 3, "changed_operation_refs": ["added", "removed"]}


def test_arranged_and_unplanned_operations_share_one_sequence_order():
    from types import SimpleNamespace

    def row(ref, sequence):
        return {"operation_ref": ref, "batch_ref": "b" * 48, "sequence": sequence}

    tasks = [row("t-max", 9007199254740991), row("t-ten-b", 10), row("t-two", 2), row("t-ten-a", 10)]
    unplanned = [row("u-ten", 10), row("u-one", 1), row("u-two", 2)]
    source = SimpleNamespace(
        facts=None,
        raw_tasks=tasks,
        disposition={},
        tasks=tasks,
        unplanned=unplanned,
    )
    for order, expected_tasks, expected_unplanned in (
            ("asc", ["t-two", "t-ten-a", "t-ten-b", "t-max"], ["u-one", "u-two", "u-ten"]),
            ("desc", ["t-max", "t-ten-b", "t-ten-a", "t-two"], ["u-ten", "u-two", "u-one"])):
        arranged, pending = scope_workspace_tasks(
            source, RunCandidateReadScope("c" * 48, order=order)
        )
        assert [item["operation_ref"] for item in arranged] == expected_tasks
        assert [item["operation_ref"] for item in pending] == expected_unplanned


@pytest.mark.parametrize("state", ("queued", "failed"))
def test_run_without_candidate_results_exports_admission_official_recommendation_and_rejects_process_anchor(
    candidate_case, state
):
    from core.models.workbench_run_receipt import FailedReceipt
    from core.services.workbench.run.decision_export import read_decision_export, write_run_decision_export
    from core.services.workbench.run.decision_process import normalize_process_filters, read_process_details
    from core.services.workbench.run.decision_source import admit_decision_query
    from core.services.workbench.run.terminal import (
        prepare_terminal_without_results,
        record_terminal_without_results,
    )
    from core.shared.refs import new_ref
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    conn = candidate_case.conn
    run_ref = candidate_case.accept(key="no-result-official-run-01")["run_ref"]
    if state == "failed":
        repo = WorkbenchRunRepository(conn)
        repo.claim(run_ref, new_ref(), "2026-09-10T12:00:01")
        failure = FailedReceipt("failed", {"code": "fixture_saved_failure", "message": "Saved worker failure"}, None)
        entry_digests = prepare_terminal_without_results(conn, run_ref, failure)
        record_terminal_without_results(
            conn, repo.head(run_ref), failure, "2026-09-10T12:00:02", entry_digests=entry_digests
        )
        conn.commit()
    # 排产受理阶段已将工序处置落盘至 WorkbenchRunJobs.dispositions_json；无候选运行在 admission_official 下可正常导出 recommendation。
    data, _snapshot = read_decision_export(
        conn, run_ref, "recommendation", bind_snapshot=lambda scope, state: state, comparison_mode="admission_official"
    )
    exported = write_run_decision_export(
        data, {"snapshot_ref": "s" * 32, "as_of": "2026-09-10T12:00:03"}, "xlsx", section="recommendation"
    )
    assert exported.filename.endswith(".xlsx")
    assert exported.row_count >= 1
    # 没有候选就没有过程 anchor：过程查看和整份导出都在解析 anchor 时返回 404，不读取过程存档。
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        for read in (
            lambda: read_process_details(
                conn,
                run_ref,
                bind_snapshot=lambda scope, state: state,
                filters=normalize_process_filters(),
                admitted_query=admit_decision_query(),
            ),
            lambda: read_decision_export(conn, run_ref, "all", bind_snapshot=lambda scope, state: state),
        ):
            with pytest.raises(WorkbenchCommandRejected) as missing:
                read()
            assert (missing.value.code, missing.value.status, str(missing.value)) == (
                "entity_not_found", 404, "这次排产还没有保存候选计算记录。")
    finally:
        conn.set_trace_callback(None)
    assert not any("PROCESS_JSON" in sql.upper() for sql in statements)


def test_due_projection_preserves_state_and_issue_across_candidate_baseline_and_reference(candidate_case, monkeypatch):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-10-16' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.1 WHERE id=?", (case.op_id,))
    for code, initial_due in (
        ("B_NULL", None),
        ("B_UNSPEC", "9999-12-31"),
        ("B_EMPTY", "2026-10-17"),
        ("B_SPACE", "2026-10-20"),
        ("B_TS", "2026-10-21"),
        ("B_BAD", "2026-10-18"),
        ("B_BLOB", "2026-10-19"),
    ):
        case.batch(code, due_date=initial_due)
        case.operation(code, unit_hours=0.1)
    case.conn.commit()

    accepted_v1 = case.accept(
        key="due-projection-v1-run-001",
        settings=case.settings("B1", "B_NULL", "B_UNSPEC", "B_EMPTY", "B_SPACE", "B_TS", "B_BAD", "B_BLOB"),
    )
    first_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted_v1["run_ref"], admit_claim=nullcontext(True))
    assert first_run["state"] == "complete", first_run
    first_cand = first_run["candidates"][0]["candidate_ref"]
    adopter = service(case.conn)
    preview = adopter.preview(first_cand)
    adopted = adopter.adopt(first_cand, preview["write_context"]["write_token"], "due-projection-adopt-001", INTENT)
    assert adopted["ok"], adopted

    case.conn.execute("UPDATE Batches SET due_date='' WHERE batch_id='B_EMPTY'")
    case.conn.execute("UPDATE Batches SET due_date='   ' WHERE batch_id='B_SPACE'")
    case.conn.execute("UPDATE Batches SET due_date='2026-10-21 12:30:00' WHERE batch_id='B_TS'")
    case.conn.execute("UPDATE Batches SET due_date='2026-02-30' WHERE batch_id='B_BAD'")
    case.conn.execute("UPDATE Batches SET due_date=? WHERE batch_id='B_BLOB'", (b"bad-due",))
    for code in ("B1", "B_NULL", "B_UNSPEC"):
        case.operation(code, seq=2, unit_hours=0.1, machine_id=None)
    case.conn.commit()

    accepted_v2 = case.accept(
        key="due-projection-v2-run-002",
        settings=case.settings("B1", "B_NULL", "B_UNSPEC", missing_resource_policy="exclude"),
    )
    second_run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted_v2["run_ref"], admit_claim=nullcontext(True))
    assert second_run["state"] in ("complete", "partial"), second_run
    run_ref = second_run["run_ref"]
    cand_ref = second_run["candidates"][0]["candidate_ref"]

    bp = Blueprint("bl_due_projection_baseline", __name__)
    register_run_candidate_baseline_routes(bp)
    case.app.register_blueprint(bp)
    client, _ = api(case)

    def due_projection(rows):
        return {
            (row["batch_label"], row["sequence"]): (
                row["due_date"],
                row["due_state"],
                row["due_issue"],
                [item["code"] for item in row["data_gaps"] if item["field"] == "due_date"],
            )
            for row in rows
        }

    def delivery_due_projection(items):
        return {
            row["batch_id"]: (row["due_date"], row["due_state"], row["due_issue"])
            for row in items
        }

    expected_selected = {
        "B1": ("2026-10-16", "specified", None, []),
        "B_NULL": (None, "invalid", "due_date_missing", ["not_recorded"]),
        "B_UNSPEC": ("9999-12-31", "unspecified", None, []),
    }
    expected_all = {
        **expected_selected,
        "B_EMPTY": (None, "invalid", "due_date_missing", ["not_recorded"]),
        "B_SPACE": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_TS": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_BAD": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_BLOB": (None, "invalid", "due_date_invalid", ["blob_metadata"]),
    }

    def get_data(path, **query):
        response = client.get(BASE + path, query_string=query)
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.headers["Cache-Control"] == "no-store"
        return response.get_json()["data"]

    workspace = read(client, f"/candidates/{cand_ref}/workspace")["data"]
    assert due_projection(workspace["tasks"]) == {(code, 1): val for code, val in expected_selected.items()}
    assert due_projection(workspace["unplanned_operations"]) == {(code, 2): val for code, val in expected_selected.items()}
    assert delivery_due_projection(workspace["delivery_risks"]["items"]) == {
        row["batch_label"]: (row["due_date"], row["due_state"], row["due_issue"])
        for row in workspace["tasks"]
    }

    baseline = get_data(f"/candidates/{cand_ref}/baseline")
    expected_comparisons = {
        **{(code, 1): val for code, val in expected_all.items()},
        **{(code, 2): val for code, val in expected_selected.items()},
    }
    assert due_projection(baseline["comparisons"]) == expected_comparisons

    reference_ws = get_data(
        f"/runs/{run_ref}/decision/reference-workspace",
        comparison_mode="admission_official",
        selected_candidate_ref=cand_ref,
        resource_view="full_candidate",
    )
    assert due_projection(reference_ws["tasks"]) == {(code, 1): val for code, val in expected_all.items()}
    assert due_projection(reference_ws["unplanned_operations"]) == {(code, 2): val for code, val in expected_selected.items()}
    assert delivery_due_projection(reference_ws["delivery_risks"]["items"]) == {
        row["batch_label"]: (row["due_date"], row["due_state"], row["due_issue"])
        for row in reference_ws["tasks"]
    }

    from core.services.workbench.facts.candidate_facts import GenerationFacts
    from core.services.workbench.facts.candidate_tasks import operation_labels
    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository

    saved_capture = WorkbenchRunCandidateRepository(case.conn).job_capture(run_ref)
    assert saved_capture is not None
    execution_rows = json.loads(saved_capture["execution_json"])
    persisted_archive = json.loads(saved_capture["conditions_archive_json"])
    persisted_facts = GenerationFacts({"facts": persisted_archive, "execution": execution_rows})
    batch_refs, baseline_version = json.loads(saved_capture["normalized_input_json"])["batch_refs"], persisted_facts.baseline["version"]
    live = ProductionFactsCapture(case.conn)
    live.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs, extra_versions=(baseline_version,)))
    archive = live.scoped_archive(batch_refs, baseline_version=baseline_version)
    memory_facts = GenerationFacts({"facts": archive, "execution": execution_rows})
    assert isinstance(memory_facts.tables["Batches"]["B_BLOB"]["due_date"], bytes)
    assert persisted_facts.tables["Batches"]["B_BLOB"]["due_date"] == {"$sqlite_blob": "YmFkLWR1ZQ=="}
    blob_op_id = next(
        op_id for op_id, row in memory_facts.tables["BatchOperations"].items() if row["batch_id"] == "B_BLOB"
    )
    blob_op_ref = memory_facts.operation_refs[blob_op_id]
    memory_blob_labels, _ = operation_labels(memory_facts, blob_op_ref)
    persisted_blob_labels, _ = operation_labels(persisted_facts, blob_op_ref)
    assert (
        memory_blob_labels["due_date"],
        memory_blob_labels["due_state"],
        memory_blob_labels["due_issue"],
        memory_blob_labels["data_gaps"],
    ) == (
        persisted_blob_labels["due_date"],
        persisted_blob_labels["due_state"],
        persisted_blob_labels["due_issue"],
        persisted_blob_labels["data_gaps"],
    ) == (
        None,
        "invalid",
        "due_date_invalid",
        [{"field": "due_date", "code": "blob_metadata", "message": "排产时这一项的记录格式无法显示，请联系维护人员核对。"}],
    )

    original_capture = WorkbenchRunCandidateRepository.job_capture
    overrides = {
        "B1": "",
        "B_NULL": "2026-02-30",
        "B_UNSPEC": {"$sqlite_blob": "YmFkLWR1ZQ=="},
    }

    def archived_damaged_capture(repo_self, target_run_ref):
        row = original_capture(repo_self, target_run_ref)
        if row is None or target_run_ref != run_ref:
            return row
        facts = json.loads(row["conditions_archive_json"])
        cols = facts["columns"]["Batches"]
        batch_idx, due_idx = cols.index("batch_id"), cols.index("due_date")
        for batch_row in facts["tables"]["Batches"]:
            if batch_row[batch_idx] in overrides:
                batch_row[due_idx] = overrides[batch_row[batch_idx]]
        patched_text = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
        return {
            **row,
            "conditions_archive_json": patched_text,
            "conditions_archive_bytes": len(patched_text.encode("utf-8")),
        }

    monkeypatch.setattr(WorkbenchRunCandidateRepository, "job_capture", archived_damaged_capture)
    get_read_cache(case.app).clear()
    damaged_ws = read(client, f"/candidates/{cand_ref}/workspace")["data"]
    expected_damaged = {
        "B1": (None, "invalid", "due_date_missing", ["not_recorded"]),
        "B_NULL": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_UNSPEC": (None, "invalid", "due_date_invalid", ["blob_metadata"]),
    }
    assert due_projection(damaged_ws["tasks"]) == {(code, 1): val for code, val in expected_damaged.items()}
    assert due_projection(damaged_ws["unplanned_operations"]) == {(code, 2): val for code, val in expected_damaged.items()}
    assert delivery_due_projection(damaged_ws["delivery_risks"]["items"]) == {
        row["batch_label"]: (row["due_date"], row["due_state"], row["due_issue"])
        for row in damaged_ws["tasks"]
    }
    damaged_baseline = get_data(f"/candidates/{cand_ref}/baseline")
    damaged_ref_ws = get_data(
        f"/runs/{run_ref}/decision/reference-workspace",
        comparison_mode="admission_official",
        selected_candidate_ref=cand_ref,
        resource_view="full_candidate",
    )
    for code, expected_val in expected_damaged.items():
        assert due_projection(damaged_baseline["comparisons"])[(code, 1)] == expected_val
        assert due_projection(damaged_baseline["comparisons"])[(code, 2)] == expected_val
        assert due_projection(damaged_ref_ws["tasks"])[(code, 1)] == expected_val
        assert due_projection(damaged_ref_ws["unplanned_operations"])[(code, 2)] == expected_val

    overrides.update(B1="   ", B_NULL="2026-10-16 12:30:00")
    get_read_cache(case.app).clear()
    whitespace_ws = read(client, f"/candidates/{cand_ref}/workspace")["data"]
    expected_whitespace = {
        "B1": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_NULL": (None, "invalid", "due_date_invalid", ["invalid_stored_value"]),
        "B_UNSPEC": (None, "invalid", "due_date_invalid", ["blob_metadata"]),
    }
    assert due_projection(whitespace_ws["tasks"]) == {(code, 1): val for code, val in expected_whitespace.items()}
    assert due_projection(whitespace_ws["unplanned_operations"]) == {(code, 2): val for code, val in expected_whitespace.items()}
    assert delivery_due_projection(whitespace_ws["delivery_risks"]["items"]) == {
        row["batch_label"]: (row["due_date"], row["due_state"], row["due_issue"])
        for row in whitespace_ws["tasks"]
    }


_PROFILE = {"slug": "v2_generated", "candidate_origin": "graph_ready_v2_generated"}
_ARTIFACT_DAMAGE = {
    "missing_top_level_key": lambda artifact: artifact.pop("evaluations"),
    "earlier_shape_key": lambda artifact: artifact.update(generation_policy_version="unified_search_v1"),
    "earlier_strategy_key": lambda artifact: artifact.update(used_strategy=artifact["sort_strategy"]),
    "missing_completion_scope": lambda artifact: artifact["metrics"]["completion"].pop("objective_scope"),
    "summary_not_object": lambda artifact: artifact.update(summary=[]),
    "result_trace_missing_key": lambda artifact: artifact["results"][0].pop("seed_source"),
    "result_trace_earlier_type_key": lambda artifact: artifact["results"][0].update(op_type_id="T1"),
    "earlier_payload_key": lambda artifact: artifact["validated_payload"].update(validation_errors=[]),
    # The values readers show as they are: they were a "data gap" on the card, the artifact is corrupt instead.
    "algo_mode_not_a_choice": lambda artifact: artifact.update(algo_mode="balanced"),
    "strategy_not_recorded": lambda artifact: artifact.update(sort_strategy=None),
    "shown_count_not_integer": lambda artifact: artifact["metrics"].update(changeover_count=1.5),
    "shown_hours_negative": lambda artifact: artifact["metrics"].update(total_tardiness_hours=-0.5),
    "utilisation_flag_not_bool": lambda artifact: artifact["metrics"].update(util_defined=1),
    "incomplete_batch_id_not_text": lambda artifact: artifact["metrics"]["completion"].update(incomplete_batch_ids=[""]),
    # The chosen plan's settings, as history conditions and the generation card show and compare them.
    "used_params_not_object": lambda artifact: artifact.update(used_params=None),
    "dispatch_mode_not_a_choice": lambda artifact: artifact.update(dispatch_mode="balanced"),
    "budget_not_positive": lambda artifact: artifact.update(time_budget_seconds=0),
    # The objective, the directions derived from it and the business facts tied to those directions.
    "objective_not_a_choice": lambda artifact: artifact.update(objective_name="min_cost"),
    "targets_not_the_objective_directions": lambda artifact: artifact["target_objectives"].reverse(),
    "representatives_not_a_list": lambda artifact: artifact.update(representative_objectives=None),
    "representative_not_a_target": lambda artifact: artifact.update(representative_objectives=["min_cost"]),
    "representative_repeated": lambda artifact: artifact.update(
        representative_objectives=artifact["target_objectives"][:1] * 2),
    "evaluation_missing_for_a_target": lambda artifact: artifact["evaluations"].pop(artifact["target_objectives"][-1]),
    "evaluation_missing_its_scope": lambda artifact: artifact["evaluations"][artifact["objective_name"]].pop("scoring_scope"),
    "scoring_scope_not_a_choice": lambda artifact: artifact["evaluations"][artifact["objective_name"]]["scoring_scope"]
        .update(objective_scope="some_batches"),
    "scoring_scope_count_not_integer": lambda artifact: artifact["evaluations"][artifact["objective_name"]]["scoring_scope"]
        .update(complete_batch_count=1.0),
    "scoring_scope_flag_not_bool": lambda artifact: artifact["evaluations"][artifact["objective_name"]]["scoring_scope"]
        .update(is_complete=1),
    "origin_not_recorded": lambda artifact: artifact.update(origin=None),
    "origin_direction_not_a_target": lambda artifact: artifact["origin"].update(search_objective="min_cost"),
    "origin_missing_its_request": lambda artifact: artifact["origin"].pop("request_id"),
    "origin_earlier_shape_key": lambda artifact: artifact["origin"].update(stage="initial"),
    # The graph-ready profile is in the origin exactly when the plan decoded with one.
    "origin_profile_without_the_plans": lambda artifact: artifact["origin"].update(graph_ready_profile=_PROFILE),
    "plan_profile_missing_from_origin": lambda artifact: artifact["used_params"].update(graph_ready_profile=_PROFILE),
    "first_found_not_integer": lambda artifact: artifact.update(first_found_elapsed_ms=1.5),
    "search_reference_not_object": lambda artifact: artifact.update(search_evidence_ref=None),
    "search_reference_missing_run": lambda artifact: artifact["search_evidence_ref"].pop("run_ref"),
    "search_event_not_positive": lambda artifact: artifact["search_evidence_ref"].update(source_event_id=0),
    # The decode outcome adoption proves and the validated operations the task rows carry.
    "summary_success_not_bool": lambda artifact: artifact["summary"].update(success="yes"),
    "summary_errors_not_list": lambda artifact: artifact["summary"].update(errors=None),
    "summary_count_negative": lambda artifact: artifact["summary"].update(failed_ops=-1),
    "validated_operation_not_identity": lambda artifact: artifact["validated_payload"].update(
        scheduled_op_ids=[str(op_id) for op_id in artifact["validated_payload"]["scheduled_op_ids"]]),
    "validated_operation_repeated": lambda artifact: artifact["validated_payload"]["scheduled_op_ids"].extend(
        artifact["validated_payload"]["scheduled_op_ids"]),
    "result_trace_not_validated": lambda artifact: artifact["results"][0].update(op_id=artifact["results"][0]["op_id"] + 1000),
}


def _serve_stored_artifact(monkeypatch, change):
    """Hand every stored candidate read the artifact as the repository returns it, with one cell changed."""
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository

    one = WorkbenchRunCandidateRepository.candidate_row

    def changed(row):
        artifact = json.loads(row[4])
        change(artifact)
        text = json.dumps(artifact, ensure_ascii=False, separators=(",", ":"))
        return row[:4] + (text, len(text.encode("utf-8")))

    monkeypatch.setattr(WorkbenchRunCandidateRepository, "candidate_row",
                        lambda repo, candidate_ref: changed(one(repo, candidate_ref)))


@pytest.mark.parametrize("damage", sorted(_ARTIFACT_DAMAGE))
def test_stored_artifact_is_admitted_once_at_the_candidate_read_boundary(candidate_case, monkeypatch, damage):
    from core.services.workbench.facts.candidate_store import CandidateStore

    case = candidate_case
    _run_ref, refs = compute(case)
    _serve_stored_artifact(monkeypatch, _ARTIFACT_DAMAGE[damage])
    store = CandidateStore(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as rejected, store.snapshot():
        store.candidate(refs[0])
    assert (rejected.value.code, rejected.value.status) == ("candidate_artifact_invalid", 500)


def _graph_profile(artifact):
    artifact["used_params"]["graph_ready_profile"] = artifact["origin"]["graph_ready_profile"] = _PROFILE
    return {"origin": artifact["origin"]}


def _repair_recorded(artifact):
    artifact["origin"].update(repair_decision={"kind": "swap"}, source_event_ref=None)
    return {"origin": artifact["origin"]}


def _no_representative(artifact):
    artifact["representative_objectives"] = []
    return {"representative_objectives": []}


def _found_at_start(artifact):
    artifact["first_found_elapsed_ms"] = 0
    return {"first_found_elapsed_ms": 0}


def _event_not_recorded(artifact):
    artifact["search_evidence_ref"]["source_event_id"] = None
    return {"search_evidence_ref": artifact["search_evidence_ref"]}


# Legal stored forms the writer produces besides the fixture's own: each one reads back as it was saved.
_ARTIFACT_LEGAL = {
    "origin_with_graph_profile": _graph_profile,
    "origin_with_repair_and_no_source_event": _repair_recorded,
    "no_representative_direction": _no_representative,
    "first_found_at_start": _found_at_start,
    "search_event_not_recorded": _event_not_recorded,
}


def test_task_rows_are_as_many_as_the_candidate_row_counts(candidate_case, monkeypatch):
    from core.services.workbench.facts.candidate_store import CandidateStore
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository

    case = candidate_case
    _run_ref, refs = compute(case)
    stored = WorkbenchRunCandidateRepository.task_rows
    monkeypatch.setattr(WorkbenchRunCandidateRepository, "task_rows",
                        lambda repo, candidate_ref, limit: list(stored(repo, candidate_ref, limit))[:-1])
    store = CandidateStore(case.conn)
    with store.snapshot():
        store.candidate(refs[0])
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            store.tasks(refs[0])
    assert (rejected.value.code, rejected.value.status) == ("candidate_artifact_invalid", 500)


def _external_operation(case):
    """B1's second operation, external: a new decode of it records no operation type of its own."""
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES ('XS1','First supplier',2)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
                      "VALUES ('P1',2,'XT','Heat treatment','external','XS1',2)")
    external = case.operation(seq=2, op_type_id="XT", op_type_name="Heat treatment", source="external",
                              supplier_id="XS1", ext_days=2, machine_id=None, operator_id=None)
    case.conn.commit()
    return external


def test_external_operations_reach_the_official_plan_with_their_archived_type(trial_case, monkeypatch):
    """Candidate and trial adoptions take every operation's type from its archived operation, decoded or seeded."""
    from core.services.workbench.facts.candidate_store import CandidateStore

    case = trial_case
    external = _external_operation(case)
    expected = (case.ref("op_type", "XT"), "Heat treatment")

    def run(key, settings=None):
        accepted = case.accept(key=key, settings=settings)
        return WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"][0]["candidate_ref"]

    def official_type(adopted):
        version = adopted["data"]["official_plan"]["version"]
        return tuple(case.conn.execute("SELECT op_type_ref, op_type_label FROM Schedule WHERE version=? AND op_id=?",
                                       (version, external)).fetchone())

    def adopt_trial(candidate_ref, suffix):
        saved = saved_scenario(case, {"base": {"candidate_ref": candidate_ref}}, changed=False, suffix=suffix)
        adopter = trial_adopter(case.conn)
        token = adopter.preview(saved["scenario_ref"])["write_context"]["write_token"]
        return adopter.adopt(saved["scenario_ref"], token, "external-type-trial-" + suffix, INTENT)

    decoded = run("external-type-run-000001")
    client, _ = api(case)
    task = next(row for row in read(client, "/candidates/" + decoded)["data"]["tasks"] if row["source"] == "external")
    assert (task["process_type_ref"], task["process_type_label"]) == expected
    adopter = service(case.conn)
    token = adopter.preview(decoded)["write_context"]["write_token"]
    assert official_type(adopter.adopt(decoded, token, "external-type-adoption-0001", INTENT)) == expected
    assert official_type(adopt_trial(run("external-type-run-000002"), "decoded")) == expected
    # The next run freezes the adopted external operation; its trace's seed record plays no part in its type.
    case.config(freeze_window_enabled="yes", freeze_window_days=3)
    case.batch("B2")
    case.operation("B2", setup_hours=0, unit_hours=1)
    case.conn.commit()
    seeded = run("external-type-run-000003", case.settings("B1", "B2"))
    store = CandidateStore(case.conn)
    with store.snapshot():
        trace = next(row for row in store.candidate(seeded)["artifact"]["results"] if row["op_id"] == external)
    assert trace["seed_source"] == "freeze_window"
    _serve_stored_artifact(monkeypatch, lambda artifact: [
        row.update(seed_source=None) for row in artifact["results"] if row["op_id"] == external])
    assert official_type(adopt_trial(seeded, "seeded")) == expected


def test_untyped_operation_has_no_type_identity(candidate_case):
    """An operation without a type (the column is nullable) reads with neither a type ref nor a type name."""
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.facts.candidate_facts import admit_generation_facts
    from core.services.workbench.facts.candidate_tasks import operation_labels
    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope

    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET op_type_id=NULL WHERE id=?", (case.op_id,))
    case.conn.commit()
    batch_ref = case.ref("batch", "B1")
    with TransactionManager(case.conn).transaction():
        capture = ProductionFactsCapture(case.conn)
        capture.bind_scope(resolve_active_scope(case.conn, batch_refs=[batch_ref]))
        archived = capture.scoped_archive([batch_ref])
    facts = admit_generation_facts({"facts": archived, "execution": []})
    labels, _ = operation_labels(facts, facts.operation_refs[case.op_id])
    assert (labels["process_type_ref"], labels["process_type_label"]) == (None, None)


@pytest.mark.parametrize("form", sorted(_ARTIFACT_LEGAL))
def test_legal_stored_artifact_forms_read_back_unchanged(candidate_case, monkeypatch, form):
    case = candidate_case
    _run_ref, refs = compute(case)
    expected = {}
    _serve_stored_artifact(monkeypatch, lambda artifact: expected.update(_ARTIFACT_LEGAL[form](artifact)))
    client, _ = api(case)
    algorithm = read(client, "/candidates/" + refs[0])["data"]["generation"]["algorithm"]
    assert {key: algorithm[key] for key in expected} == expected


def test_candidate_delivery_marks_closed_out_batch_as_actual_without_counting_scheduled_ops(candidate_case):
    """同选排产起日前已结案批次时，候选交付页明确标示结案实绩且不将其记为候选已排工序。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    prev_v1 = adopter.preview(v1_cands[0])
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(v1_cands[0], prev_v1["write_context"]["write_token"], "cand-closeout-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )

    accepted = case.accept(key="cand-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    cands = [row["candidate_ref"] for row in WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))["candidates"]]
    client, _ = api(case)
    ws = read(client, "/candidates/" + cands[0])["data"]
    delivery = ws["delivery_risks"]
    assert delivery["basis"]["actual_completion"] == "closed_out_batches"
    assert delivery["basis"]["actual_delivery"] == "closed_out_batches"
    by_batch = {row["batch_id"]: row for row in delivery["items"]}
    b1, b2 = by_batch["B1"], by_batch["B2"]
    assert b1["delivery_source"] == "closed_out_actual"
    assert b1["scheduled_operation_count"] == 0
    assert b1["unscheduled_operation_count"] == 0
    assert b1["ordinary_unscheduled_operation_count"] == 0
    assert b1["task_count"] == 0
    assert b1["schedule_complete"] is True
    assert b1["completion_state"] == "complete"
    assert b1["planned_finish"] == "2026-09-09T10:00:00"
    assert b1["risk"] == "overdue" and b1["delay_hours"] == 10.0
    assert b1["last_operations"] == []
    assert b2["delivery_source"] == "planned"
    assert b2["scheduled_operation_count"] == 1 and b2["schedule_complete"] is True
    assert delivery["summary"]["complete_batch_count"] == 1
    assert delivery["summary"]["closed_out_batch_count"] == 1
    assert delivery["summary"]["incomplete_batch_count"] == 0

    # 候选 /analysis 与值班台 /comparison 对跨口径结案批次均不将既成实绩减原计划算成拖期恶化。
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.facts.delivery_projection import delivery_batch_delta
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison

    assert delivery_batch_delta(b1, b1) == {
        "finish_delta_hours": 0.0,
        "delay_delta_hours": 0.0,
        "change_kinds": ["unchanged"],
    }
    analysis_resp = client.get(BASE + "/candidates/" + cands[0] + "/analysis")
    assert analysis_resp.status_code == 200, analysis_resp.get_json()
    analysis = analysis_resp.get_json()["data"]
    analysis_b1 = next(row for row in analysis["batches"] if row["batch_id"] == "B1")
    assert analysis_b1["finish_delta_hours"] is None
    assert analysis_b1["delay_delta_hours"] is None
    assert analysis_b1["change_kinds"] == ["unknown"]
    assert analysis["delivery_deltas"]["overdue_count"] is None
    assert analysis["delivery_deltas"]["total_tardiness_hours"] is None

    comparison, *_ = read_candidate_comparison(
        case.conn, RunCandidateReadScope(cands[0])
    )
    cmp_b1 = next(row for row in comparison["batches"] if row["batch_id"] == "B1")
    assert cmp_b1["finish_delta_hours"] is None
    assert cmp_b1["delay_delta_hours"] is None
    assert cmp_b1["change_kinds"] == ["unknown"]
    assert comparison["summary"]["after"]["complete_batch_count"] == 1
    assert comparison["summary"]["after"]["closed_out_batch_count"] == 1

    # 仅筛选非结案批次 B2 时，delivery_risks.basis 保持 not_evaluated。
    b2_only = read(client, "/candidates/" + cands[0], batch_ref=case.ref("batch", "B2"))["data"]["delivery_risks"]
    assert b2_only["basis"]["actual_completion"] == "not_evaluated"
    assert b2_only["basis"]["actual_delivery"] == "not_evaluated"
    assert [row["batch_id"] for row in b2_only["items"]] == ["B2"]


def test_single_batch_scope_projects_unplanned_operations_only_for_requested_batch(candidate_case, monkeypatch):
    """单批筛选读取候选工作区时，仅投影所选批次的未排工序，不顺带投影其他批次。"""
    from core.services.workbench.facts import candidate_read_source

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=6 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-10")
    case.operation("B2", unit_hours=4)
    case.batch("B3", quantity=1, due_date="2026-09-10")
    case.operation("B3", unit_hours=4)
    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    _, refs = compute(case, case.settings("B1", "B2", "B3", end_date="2026-09-09"))

    seen_dispositions = []
    original = candidate_read_source.unplanned_projection

    def spy_unplanned(disposition, *args, **kwargs):
        seen_dispositions.append(set(disposition))
        return original(disposition, *args, **kwargs)

    monkeypatch.setattr(candidate_read_source, "unplanned_projection", spy_unplanned)
    client, _ = api(case)
    b2_ref = case.ref("batch", "B2")
    ws = read(client, "/candidates/" + refs[0], batch_ref=b2_ref)["data"]
    assert len(ws["unplanned_operations"]) == 1
    assert ws["unplanned_operations"][0]["batch_ref"] == b2_ref
    assert len(seen_dispositions) == 1
    assert seen_dispositions[0] == {ws["unplanned_operations"][0]["operation_ref"]}


def test_bounded_export_stream_seek_and_candidate_export_narrow_pushdown(candidate_case, monkeypatch):
    import gc

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.facts.bounded_export_stream import bounded_export_stream
    from core.services.workbench.plan import export as plan_export_mod
    from core.services.workbench.run import candidate_export as cand_export_mod
    from data.repositories.workbench_run_candidate_repo import WorkbenchRunCandidateRepository
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    # 1. BoundedExportStream 按写前 tell() + nbytes 计入上限：ZIP 回跳覆写头不虚增字节，真实越界立即熔断。
    with bounded_export_stream(max_bytes=100, error_code="too_big", error_message="too big") as stream:
        stream.write(b"x" * 100)
        stream.seek(0)
        stream.write(b"y" * 20)
        assert len(stream.read_bytes()) == 100
        stream.seek(100)
        with pytest.raises(WorkbenchCommandRejected) as over:
            stream.write(b"z")
        assert over.value.code == "too_big"

    # 2. 候选单批、窄窗、以及「单批 + 窄窗联合」导出在仓储层直接下推工序集与微秒窗口，SQL 仅返回窗内工序。
    case = candidate_case
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1 WHERE id=?", (case.op_id,))
    case.operation("B1", seq=2, setup_hours=0, unit_hours=1.0)
    case.batch("B2", quantity=1, due_date="2026-09-12")
    case.operation("B2", unit_hours=1.0)
    case.batch("B_OUT", quantity=1, due_date="2026-09-12")
    case.operation("B_OUT", unit_hours=1.0)
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-12"))
    client, statements = api(case)
    b1_ref = case.ref("batch", "B1")
    b_out_ref = case.ref("batch", "B_OUT")
    b1_ws = read(client, "/candidates/" + refs[0], batch_ref=b1_ref)
    assert len(b1_ws["data"]["tasks"]) == 2
    first_task = min(b1_ws["data"]["tasks"], key=lambda item: item["start"])
    win_q = {"range_start": first_task["start"], "range_end": first_task["end"]}
    win_ws = read(client, "/candidates/" + refs[0], **win_q)
    joint_ws = read(client, "/candidates/" + refs[0], batch_ref=b1_ref, **win_q)
    assert len(joint_ws["data"]["tasks"]) == 1
    empty_win_q = {"range_start": "2026-09-11T14:00:00", "range_end": "2026-09-11T15:00:00"}
    empty_joint_ws = read(client, "/candidates/" + refs[0], batch_ref=b1_ref, **empty_win_q)
    assert empty_joint_ws["data"]["tasks"] == []

    with monkeypatch.context() as scoped_guard:
        scoped_guard.setattr(
            WorkbenchRunCandidateRepository,
            "task_rows",
            lambda *_a, **_kw: pytest.fail("Scoped candidate export must not load full task_rows"),
        )
        b1_csv = client.get(
            BASE + "/candidates/" + refs[0] + "/export",
            query_string={"format": "csv", "batch_ref": b1_ref, "snapshot_ref": b1_ws["meta"]["snapshot_ref"]},
        )
        assert b1_csv.status_code == 200 and b1_csv.headers["X-Workbench-Task-Count"] == "2"

        win_xlsx = client.get(
            BASE + "/candidates/" + refs[0] + "/export",
            query_string={"format": "xlsx", **win_q, "snapshot_ref": win_ws["meta"]["snapshot_ref"]},
        )
        assert win_xlsx.status_code == 200

        # R1-MIN-5：单批 + 窄窗联合导出 SQL 仅返回窗内的 1 道工序，不在 Python 做二次 overlaps 裁切。
        returned_counts = []
        orig_for_ops = WorkbenchRunCandidateRepository.task_rows_for_operations

        def spy_for_ops(repo, candidate_ref, operation_refs, *, window=None):
            rows = list(orig_for_ops(repo, candidate_ref, operation_refs, window=window))
            returned_counts.append((window is not None, len(rows)))
            return iter(rows)

        scoped_guard.setattr(WorkbenchRunCandidateRepository, "task_rows_for_operations", spy_for_ops)
        statements.clear()
        joint_csv = client.get(
            BASE + "/candidates/" + refs[0] + "/export",
            query_string={
                "format": "csv",
                "batch_ref": b1_ref,
                **win_q,
                "snapshot_ref": joint_ws["meta"]["snapshot_ref"],
            },
        )
        empty_joint_csv = client.get(
            BASE + "/candidates/" + refs[0] + "/export",
            query_string={
                "format": "csv",
                "batch_ref": b1_ref,
                **empty_win_q,
                "snapshot_ref": empty_joint_ws["meta"]["snapshot_ref"],
            },
        )
    assert joint_csv.status_code == 200 and joint_csv.headers["X-Workbench-Task-Count"] == "1"
    assert empty_joint_csv.status_code == 200 and empty_joint_csv.headers["X-Workbench-Task-Count"] == "0"
    assert returned_counts == [(True, 1), (True, 0)]
    task_queries = [s for s in statements if "WorkbenchRunCandidateTasks" in s]
    assert len(task_queries) == 2 and all("t.start_us <" in s for s in task_queries)
    assert all("ORDER BY" not in s.upper() for s in task_queries)

    # R2-OD-1：真实 HTTP 外批工作区无票直返 404（零任务表 SQL、零孤儿快照登记）；持合法快照换传外批工作区/导出均返 409（零任务表 SQL）。
    from flask import current_app

    out_ws = read(client, "/candidates/" + refs[0])
    token_bucket = current_app.extensions["aps_public_opaque_tokens"]["workbench-read-v1"]["tokens"]
    before_token_count = len(token_bucket)

    statements.clear()
    out_ws_resp = client.get(BASE + "/candidates/" + refs[0] + "/workspace", query_string={"batch_ref": b_out_ref})
    assert out_ws_resp.status_code == 404 and out_ws_resp.get_json()["error"]["code"] == "entity_not_found"
    assert not any("WorkbenchRunCandidateTasks" in s for s in statements)
    assert len(token_bucket) == before_token_count

    statements.clear()
    rebound_out_ws = client.get(
        BASE + "/candidates/" + refs[0] + "/workspace",
        query_string={"batch_ref": b_out_ref, "snapshot_ref": out_ws["meta"]["snapshot_ref"]},
    )
    assert rebound_out_ws.status_code == 409 and rebound_out_ws.get_json()["error"]["code"] == "snapshot_stale"
    assert not any("WorkbenchRunCandidateTasks" in s for s in statements)
    assert not any("WorkbenchRunDecisionReadModels" in s or "WorkbenchRunJobs" in s for s in statements)

    statements.clear()
    rebound_out_export = client.get(
        BASE + "/candidates/" + refs[0] + "/export",
        query_string={"format": "csv", "batch_ref": b_out_ref, "snapshot_ref": out_ws["meta"]["snapshot_ref"]},
    )
    assert rebound_out_export.status_code == 409 and rebound_out_export.get_json()["error"]["code"] == "snapshot_stale"
    assert not any("WorkbenchRunCandidateTasks" in s for s in statements)

    # 3. R1-MIN-7：候选与正式计划 XLSX 导出超预算熔断返 413 时，ZipFile 在临时流关闭前有序解绑，零 unraisable 析构异常。
    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(cand_export_mod, "MAX_RESPONSE_BYTES", 200)
        aborted_cand = client.get(
            BASE + "/candidates/" + refs[0] + "/export",
            query_string={"format": "xlsx", "snapshot_ref": out_ws["meta"]["snapshot_ref"]},
        )
        gc.collect()
    assert aborted_cand.status_code == 413
    assert aborted_cand.get_json()["error"]["code"] == "candidate_capacity_exceeded"

    adopted = service(case.conn).adopt(refs[0], preview(case, refs[0]), "cand-export-adopt-413", INTENT)
    plan_ref = adopted["data"]["official_plan"]["plan_ref"]
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService

    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as ctx:
        plan_ws, _ = reader.export_workspace(ctx, PlanReadScope(plan_ref))
    with monkeypatch.context() as plan_budget_patch:
        plan_budget_patch.setattr(plan_export_mod, "MAX_WINDOW_RESPONSE_BYTES", 200)
        with pytest.raises(WorkbenchCommandRejected) as aborted_plan:
            plan_export_mod.write_plan_export(
                plan_ws, {"snapshot_ref": "snap", "as_of": "2026-09-09T08:00:00"}, "xlsx"
            )
        gc.collect()
    assert aborted_plan.value.status == 413 and aborted_plan.value.code == "query_too_large"


def test_candidate_identity_and_analysis_reject_malformed_candidate_ref_with_zero_sql(candidate_case):
    """R4-MIN-7：候选 /identity、/analysis 及同族入口对非法 candidate_ref=C1 前置格式准入，0 次 SQL 返回 400 invalid_input；
    合法不存在的 48 位引用保持返回 404 entity_not_found。"""
    client, statements = api(candidate_case)
    for suffix in ("", "/workspace", "/identity", "/analysis", "/adoptions"):
        statements.clear()
        bad = client.get(BASE + "/candidates/C1" + suffix)
        assert bad.status_code == 400, (suffix, bad.get_json())
        assert bad.get_json()["error"]["code"] == "invalid_input"
        assert statements == [], (suffix, statements)

        missing = client.get(BASE + "/candidates/" + ("f" * 48) + suffix)
        assert missing.status_code == 404, (suffix, missing.get_json())
        assert missing.status_code == 404 and missing.get_json()["error"]["code"] == "entity_not_found"


def test_candidate_identity_deep_link_judges_saved_summary_once(candidate_case):
    """b3.2：只带候选号的深链 /identity 对已保存摘要只判一次 JSON 合法性，label 与目录状态在门内点取。"""
    case = candidate_case
    _run_ref, refs = compute_two_objectives(case)
    client, statements = api(case)
    resp = client.get(f"{BASE}/candidates/{refs[0]}/identity")
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["candidate_ref"] == refs[0] and data["status"] == "completed" and data["label"]
    identity_sql = [s for s in statements if "WorkbenchRunCandidates" in s and "WorkbenchRunCandidateReadModels" in s]
    assert len(identity_sql) == 1, identity_sql
    program = case.conn.execute("EXPLAIN " + identity_sql[0]).fetchall()
    assert sum(1 for row in program if row[1] == "Function" and row[5].startswith("json_valid(")) == 1


def test_candidate_first_reads_issue_zero_read_tokens_on_413_and_skip_redundant_ref_readmission(
    candidate_case, monkeypatch
):
    """R6-MIN-1b + R6-OD-23 + R6-OD-24：候选列表、工作区、身份、分析、采用记录与基准对照全部无票首读在 413 时零登记读票，
    临界精确字节预算下返回 200；候选工作区直接构造 AdmittedDecisionQuery 不二次重验 candidate_ref。"""
    from core.services.workbench.run import decision_source as decision_source_mod
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import run_candidates as run_candidates_route

    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    cand_ref, sibling_ref = refs[0], refs[1]
    bp_base = Blueprint("bu_baseline_r6", __name__)
    register_run_candidate_baseline_routes(bp_base)
    case.app.register_blueprint(bp_base)
    client, statements = api(case)

    paths = (
        f"{BASE}/runs/{run_ref}/candidates",
        f"{BASE}/candidates/{cand_ref}",
        f"{BASE}/candidates/{cand_ref}/workspace",
        f"{BASE}/candidates/{cand_ref}/identity",
        f"{BASE}/candidates/{cand_ref}/analysis",
        f"{BASE}/candidates/{cand_ref}/adoptions",
        f"{BASE}/candidates/{cand_ref}/baseline",
    )
    for path in paths:
        baseline_resp = client.get(path)
        assert baseline_resp.status_code == 200, (path, baseline_resp.get_json())
        exact_len = len(baseline_resp.data)

        client.application.extensions.pop(_EXTENSION_KEY, None)
        with monkeypatch.context() as mp_over:
            mp_over.setattr(run_candidates_route, "MAX_RESPONSE_BYTES", exact_len - 1)
            over_resp = client.get(path)
        assert over_resp.status_code == 413, (path, over_resp.get_json())
        assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {}), path

        with monkeypatch.context() as mp_exact:
            mp_exact.setattr(run_candidates_route, "MAX_RESPONSE_BYTES", exact_len)
            ok_resp = client.get(path)
        assert ok_resp.status_code == 200 and len(ok_resp.data) == exact_len, path
        tokens = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
        assert len(tokens) == 1, path

    get_read_cache(client.application).clear()
    statements.clear()
    with monkeypatch.context() as mp_admit:
        mp_admit.setattr(
            decision_source_mod,
            "admit_decision_query",
            lambda *_a, **_kw: pytest.fail("候选工作区已通过 RunCandidateReadScope 校验，不应重调 admit_decision_query"),
        )
        ws_resp = client.get(f"{BASE}/candidates/{cand_ref}/workspace")
    assert ws_resp.status_code == 200
    ws_token = ws_resp.get_json()["meta"]["snapshot_ref"]
    cand_sql = [s for s in statements if "WorkbenchRunCandidates" in s]
    assert cand_sql
    assert not any("WHERE run_ref" in s or "ORDER BY sequence" in s or sibling_ref in s for s in cand_sql)
    assert not any("WorkbenchRunDecisionReadModels" in s for s in statements)

    sibling_base_token = client.get(f"{BASE}/candidates/{sibling_ref}/baseline").get_json()["meta"]["snapshot_ref"]
    for wrong_token in (ws_token, sibling_base_token):
        get_read_cache(client.application).clear()
        statements.clear()
        wrong_resp = client.get(
            f"{BASE}/candidates/{cand_ref}/baseline",
            query_string={"snapshot_ref": wrong_token},
        )
        assert wrong_resp.status_code == 409
        assert wrong_resp.get_json()["error"]["code"] == "snapshot_stale"
        assert not any("artifact_json" in s for s in statements)
        assert not any("WorkbenchRunCandidateTasks" in s for s in statements)
        assert not any(
            "WorkbenchRunCandidates" in s and ("WHERE run_ref" in s or "ORDER BY sequence" in s)
            for s in statements
        )

    get_read_cache(client.application).clear()
    statements.clear()
    base_resp = client.get(f"{BASE}/candidates/{cand_ref}/baseline")
    assert base_resp.status_code == 200
    base_cand_sql = [s for s in statements if "WorkbenchRunCandidates" in s]
    assert base_cand_sql
    assert not any("WHERE run_ref" in s or "ORDER BY sequence" in s or sibling_ref in s for s in base_cand_sql)
