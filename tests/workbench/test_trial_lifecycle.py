"""Real draft and scenario persistence, lossless restoration and exact refs."""

from collections import Counter
from types import SimpleNamespace

import pytest
from flask import g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial_catalog import TrialCatalogScope
from core.models.workbench_trial_codec import load_object
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.trial_policy import load_scenario_with_resources
from data.repositories.workbench_trial_catalog_repo import WorkbenchTrialCatalogRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests._support.gantt_current_js import run_current_js
from tests.workbench.trial_support import (
    BASE,
    api,
    assert_legacy_retained,
    candidate,
    change,
    connect,
    create,
    official,
    read_draft,
    read_scenario,
    service,
    snapshot,
)
from tests.workbench.trial_support import trial_case as trial_case


@pytest.mark.parametrize("kind", ["official", "candidate"])
def test_complete_create_change_save_and_reopen(trial_case, kind, monkeypatch):
    case = trial_case
    intent = official(case) if kind == "official" else candidate(case)
    before = snapshot(case.conn)
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.trial import calendar, projection, validation
    from core.services.workbench.trial import service as trial_service
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository

    calls, table_reads, statements = Counter(), Counter(), []
    original_compare = ProductionFactsCapture.matches_admitted

    def compared(capture, archived):
        calls["matches_admitted"] += 1
        return original_compare(capture, archived)

    monkeypatch.setattr(ProductionFactsCapture, "matches_admitted", compared)
    original_spans = validation.admitted_spans

    def spans(*args, **kwargs):
        calls["admitted_spans"] += 1
        return original_spans(*args, **kwargs)

    monkeypatch.setattr(validation, "admitted_spans", spans)
    original_estimate = validation.estimate
    original_cal_duration = calendar.original_duration

    def tracked_estimate(*args, **kwargs):
        calls["estimate"] += 1
        return original_estimate(*args, **kwargs)

    def tracked_duration(*args, **kwargs):
        calls["original_duration"] += 1
        return original_cal_duration(*args, **kwargs)

    monkeypatch.setattr(validation, "estimate", tracked_estimate)
    monkeypatch.setattr(calendar, "original_duration", tracked_duration)
    monkeypatch.setattr(validation, "original_duration", tracked_duration)
    monkeypatch.setattr(projection, "original_duration", tracked_duration)
    for method in ("draft_scalar_header", "draft_admission_header", "draft_archives", "draft_rows", "changes"):
        original = getattr(WorkbenchTrialRepository, method)

        def tracked(repo, *args, _method=method, _original=original, **kwargs):
            calls[_method] += 1
            return _original(repo, *args, **kwargs)

        monkeypatch.setattr(WorkbenchTrialRepository, method, tracked)
    original_table = WorkbenchPreflightFactsRepository.capture_table

    def table_read(repo, name):
        table_reads[name] += 1
        return original_table(repo, name)

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", table_read)
    original_rows = trial_service.bind_scenario_rows
    original_facts = GenerationFacts.__init__

    def projected(*args, **kwargs):
        calls["bind_scenario_rows"] += 1
        return original_rows(*args, **kwargs)

    def generation_facts(facts, *args, **kwargs):
        calls["generation_facts"] += 1
        return original_facts(facts, *args, **kwargs)

    monkeypatch.setattr(trial_service, "bind_scenario_rows", projected)
    monkeypatch.setattr(GenerationFacts, "__init__", generation_facts)
    case.conn.set_trace_callback(statements.append)
    draft = create(case, intent)
    case.conn.set_trace_callback(None)
    assert table_reads and set(table_reads.values()) <= {1, 2} and 2 in table_reads.values()
    assert (
        calls["draft_scalar_header"]
        == calls["draft_admission_header"]
        == calls["draft_archives"]
        == calls["draft_rows"]
        == calls["changes"]
        == calls["matches_admitted"]
        == 0
    )
    assert not any(
        sql.upper().startswith("SELECT") and "COUNT(" in sql.upper() and "FROM WORKBENCHTRIALROWS" in sql.upper()
        for sql in statements
    )
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert set(draft["validation"]) == {"constraints_status", "issues"}
    # 创建时按本事务现场表投影，重新打开时按草稿存档投影：两条来源经同一读接口得到同一产能与基础方案身份。
    reopened = read_draft(case.conn, draft["draft_ref"])
    assert reopened["capacity"] == draft["capacity"] and reopened["base_identity"] == draft["base_identity"]
    calls.clear()
    statements.clear()
    case.conn.set_trace_callback(statements.append)
    updated = change(case, draft)["data"]
    case.conn.set_trace_callback(None)
    assert (
        calls["draft_scalar_header"]
        == calls["draft_archives"]
        == calls["draft_rows"]
        == calls["changes"]
        == calls["matches_admitted"]
        == 1
    )
    assert calls["draft_admission_header"] == 0
    # 拖动只在改之前准入一遍各行起止，复核沿用这份起止（本行换成新算出的），同一行日历估算与原工时均只算一次。
    assert calls["admitted_spans"] == 1
    assert calls["estimate"] == 1 and calls["original_duration"] == 1
    assert not any(
        sql.upper().startswith("SELECT") and "COUNT(" in sql.upper() and "FROM WORKBENCHTRIALROWS" in sql.upper()
        for sql in statements
    )
    task = updated["tasks"][0]
    assert task["start"] == "2026-09-09T13:00:00"
    assert task["end"] == "2026-09-09T16:00:00"
    assert task["task_ref"] == draft["tasks"][0]["task_ref"]
    assert task["hours"] == draft["tasks"][0]["hours"]
    assert task["machine_ref"] == case.ref("machine", "M2")
    assert task["operator_ref"] == case.ref("operator", "O2")
    assert updated["validation"]["constraints_status"] == "valid", updated["validation"]
    conn = connect(case.path)
    try:
        restored = read_draft(conn, draft["draft_ref"])
        assert restored["tasks"] == updated["tasks"]
        saved = service(conn).save(
            draft["draft_ref"],
            {"name": "Saved trial"},
            restored["write_context"]["write_token"],
            "trial-save-0000000001",
        )["data"]
        assert saved["scenario_ref"] != draft["draft_ref"]
        assert saved["tasks"][0]["task_ref"] != task["task_ref"]
        calls.clear()
        assert read_scenario(conn, saved["scenario_ref"]) == saved
        assert calls["draft_admission_header"] == calls["draft_rows"] == calls["bind_scenario_rows"] == 1
        assert calls["generation_facts"] == (1 if kind == "candidate" else 0)

        def no_write_binding(*args, **kwargs):
            raise AssertionError("已保存的草稿只读，读取时不建写入快照")

        with monkeypatch.context() as patch:
            patch.setattr(projection, "write_snapshot", no_write_binding)
            closed = read_draft(conn, draft["draft_ref"])
        assert closed["status"] == "saved" and closed["write_context"]["write_token"] is None

        calls.clear()

        def forbid_closed_draft_load(*args, **kwargs):
            raise AssertionError("已关闭草稿必须凭轻量草稿头直接按 stale_write 拒绝，不再装载草稿行或执行台账")

        with monkeypatch.context() as patch:
            patch.setattr(WorkbenchTrialRepository, "draft_admission_header", forbid_closed_draft_load)
            patch.setattr(WorkbenchTrialRepository, "draft_archives", forbid_closed_draft_load)
            patch.setattr(WorkbenchTrialRepository, "draft_rows", forbid_closed_draft_load)
            patch.setattr(trial_service, "ledger_read_snapshot", forbid_closed_draft_load)
            with pytest.raises(WorkbenchCommandRejected) as stale_closed:
                service(conn).discard(
                    draft["draft_ref"],
                    {"confirm": True},
                    restored["write_context"]["write_token"],
                    "trial-discard-after-save-01",
                )
        assert (stale_closed.value.code, stale_closed.value.status) == ("stale_write", 409)
        assert calls["draft_scalar_header"] == 1
        assert calls["draft_admission_header"] == calls["draft_archives"] == calls["draft_rows"] == 0
    finally:
        conn.close()
    assert_legacy_retained(before, snapshot(case.conn))
    repo = WorkbenchTrialRepository(case.conn)
    stored_header = repo.scenario_header(saved["scenario_ref"])
    assert stored_header is not None and "snapshot_hash" not in stored_header
    assert "resources_json" in stored_header
    raw_archive = load_object(stored_header["snapshot_json"])
    assert not ({"capacity", "change_history", "resources"} & set(raw_archive["snapshot"]))
    stored_resources = load_object(stored_header["resources_json"])
    assert set(stored_resources) == {"machines", "operators", "authorizations", "op_types"}
    # 任务正文只存保存时现场才有的执行状态与保护判定，其余由绑定的来源草稿行重新投影；读回仍与保存结果一致（见上）。
    assert all(set(load_object(row["payload_json"])) == {"execution", "locked"}
               for row in repo.iter_scenario_rows(saved["scenario_ref"]))
    stored_draft = repo.draft_admission_header(draft["draft_ref"])
    assert stored_draft is not None and "admission_hash" not in stored_draft
    assert all("original_hash" not in row for row in repo.draft_rows(draft["draft_ref"]))
    admission = load_object(
        case.conn.execute(
            "SELECT admission_json FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
    )
    assert set(admission["facts"]) == {"columns", "tables", "revisions"}
    if kind == "candidate":
        assert "candidate_ref" in draft["base"] and "plan_ref" not in draft["base"]
        assert task["source_task_ref"] is None
        assert isinstance(admission["source"], dict)
        assert "artifact" not in admission["source"]
        assert "capture" not in admission["source"]
        assert {"run_ref", "candidate_ref", "dispositions", "identity"} <= set(admission["source"])

    # Post-save resource renames must never drift a reopened saved scenario.
    case.conn.execute("UPDATE Machines SET name='Post-save Lathe 2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Post-save Operator 2' WHERE operator_id='O2'")
    case.conn.commit()
    assert read_scenario(case.conn, saved["scenario_ref"]) == saved


def test_compact_scenario_codec_strips_ui_redundancy_and_enforces_byte_limit(monkeypatch):
    from datetime import date

    from core.models import workbench_trial_scenario_archive as codec

    # 任务载荷只按键表存保存时现场才有的执行状态与保护判定；投影字段（如 part_name）、operation_effort 和所在行的
    # 三列都不存，三列读回时由永久行给出。
    tasks = [
        {
            "execution": {"remark": "保存任务正文" * 40, "sequence": index},
            "locked": False,
            "row_ref": format(index, "048x"),
            "task_ref": format(100 + index, "048x"),
            "source_row_ref": format(200 + index, "048x"),
            "part_name": "读取时重新投影",
            "operation_effort": {"before": {"ui": True}, "after": {"ui": True}},
        }
        for index in range(1, 5)
    ]
    effort = {"effort_basis": "runtime_requirement_v1", "items": []}
    resources_data = {
        "machines": [{"ref": "m1", "business_code": "M1", "label": "Lathe 1", "status": "active"}],
        "operators": [],
        "authorizations": [],
        "op_types": [],
    }
    snapshot_input = {
        "name": "中文试调",
        "saved_date": date(2026, 10, 15),
        "binary": b"\x00\xff",
        "operation_effort": effort,
        "comparison": {"basis": "draft_original", "preparation_common": {"recomputed": True}},
        "unplanned_operations": [{"operation_ref": "op1", "operation_effort": {"recomputed": True}}],
        "frozen_operation_refs": [],
        "capacity": {"huge_ui_tree": [1, 2, 3]},
        "change_history": [{"change_ref": "c1"}],
        "resources": {"machines": [], "operators": [], "authorizations": []},
        "tasks": tasks,
    }
    resources_json, resources_bytes = codec.encode_scenario_resources(resources_data)
    encoded = codec.encode_scenario(snapshot_input, resources_bytes=resources_bytes)
    total_bytes = (
        len(encoded.header.encode("utf-8"))
        + resources_bytes
        + sum(len(text.encode("utf-8")) for text in encoded.tasks)
    )
    expected_compact = {
        "name": "中文试调",
        "saved_date": date(2026, 10, 15),
        "binary": b"\x00\xff",
        "operation_effort": effort,
        "comparison": {"basis": "draft_original"},
        "unplanned_operations": [{"operation_ref": "op1"}],
        "frozen_operation_refs": [],
        "tasks": [{key: value for key, value in row.items() if key not in ("operation_effort", "part_name")}
                  for row in tasks],
    }
    repo = SimpleNamespace(
        conn=None,
        scenario_header=lambda _ref: {
            "scenario_ref": "saved",
            "revision": 1,
            "saved_at": "2026-09-10T12:00:00",
            "snapshot_json": encoded.header,
            "resources_json": resources_json,
        },
        iter_scenario_rows=lambda _ref: [
            {"row_ref": row["row_ref"], "task_ref": row["task_ref"], "source_row_ref": row["source_row_ref"],
             "payload_json": text}
            for row, text in zip(tasks, encoded.tasks)
        ],
    )
    header = repo.scenario_header("saved")
    assert load_scenario_with_resources(repo, "saved", header=header)[1] == expected_compact
    monkeypatch.setattr(codec, "MAX_TRIAL_BYTES", total_bytes)
    assert load_scenario_with_resources(repo, "saved", header=header)[1] == expected_compact

    def redundant(*args, **kwargs):
        raise AssertionError("Canonical stored fragments already own their text and task bodies")

    with monkeypatch.context() as read:
        read.setattr(codec, "encode_trial_text", redundant)
        assert load_scenario_with_resources(repo, "saved", header=header)[1] == expected_compact
    monkeypatch.setattr(codec, "MAX_TRIAL_BYTES", total_bytes - 1)
    for operation in (
        lambda: codec.encode_scenario(snapshot_input, resources_bytes=resources_bytes),
        lambda: load_scenario_with_resources(repo, "saved", header=header),
    ):
        with pytest.raises(WorkbenchCommandRejected) as error:
            operation()
        assert (error.value.code, error.value.status) == ("query_too_large", 413)


def test_http_trial_write_time_comes_from_the_app_clock(trial_case):
    from datetime import datetime

    from web.runtime_host import install_wall_clock

    case = trial_case
    intent = official(case)
    client = api(case)
    install_wall_clock(case.app, lambda: datetime(2026, 10, 7, 23, 59, 59, 900000))
    token = client.post("/api/workbench/v1/trial/drafts/preview", json=intent).get_json()["data"]["write_context"][
        "write_token"
    ]
    response = client.post(
        "/api/workbench/v1/trial/drafts", json={"request_key": "trial-create-clock-01", "write_token": token, "input": intent}
    )
    assert response.status_code == 200, response.get_json()
    draft = response.get_json()["data"]
    assert draft["created_at"] == draft["updated_at"] == "2026-10-07T23:59:59"

def test_http_trial_preview_refuses_batches_past_the_bound_and_names_it(trial_case, monkeypatch):
    from core.models import workbench_trial

    case = trial_case
    case.batch("B2")
    intent = official(case)
    refs = [case.ref("batch", "B1"), case.ref("batch", "B2")]
    client = api(case)
    monkeypatch.setattr(workbench_trial, "MAX_WINDOW_BATCHES", 1)
    admitted = client.post("/api/workbench/v1/trial/drafts/preview", json=dict(intent, scope={"batch_refs": refs[:1]}))
    assert admitted.status_code == 200, admitted.get_json()
    refused = client.post("/api/workbench/v1/trial/drafts/preview", json=dict(intent, scope={"batch_refs": refs}))
    assert refused.status_code == 400 and refused.get_json()["error"]["code"] == "invalid_input"
    assert refused.get_json()["error"]["message"] == "一次最多选 1 个批次，请缩小范围后重试。"


def test_http_trial_reads_and_catalogs_prebind_snapshot_before_heavy_projections(trial_case, monkeypatch):
    from core.services.workbench.trial import catalog as trial_catalog
    from core.services.workbench.trial import projection
    from core.services.workbench.trial import service as trial_service

    case = trial_case
    draft = create(case)
    saved = service(case.conn).save(
        draft["draft_ref"], {"name": "Prebind scenario"}, draft["write_context"]["write_token"], "trial-save-prebind-01"
    )["data"]
    client = api(case)

    draft_res = client.get("/api/workbench/v1/trial/drafts/" + draft["draft_ref"]).get_json()
    scenario_res = client.get("/api/workbench/v1/trial/scenarios/" + saved["scenario_ref"]).get_json()
    catalog_res = client.get("/api/workbench/v1/trial/drafts").get_json()
    draft_snap = draft_res["meta"]["snapshot_ref"]
    scenario_snap = scenario_res["meta"]["snapshot_ref"]
    catalog_snap = catalog_res["meta"]["snapshot_ref"]

    # Advance source revision so draft/catalog snapshot_refs become stale while saved scenario stays valid.
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P-STALE','Stale trigger')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B-UNRELATED','P-STALE',2)")
    case.conn.commit()
    # 目录只绑试调记录：改零件、新增无关批次、发布新正式计划后目录续页读票仍有效；新建一份试调草稿后读票过期。
    case.plan(2, [case.op_id])
    kept_catalog = client.get(f"/api/workbench/v1/trial/drafts?snapshot_ref={catalog_snap}")
    assert kept_catalog.status_code == 200, kept_catalog.get_json()
    assert kept_catalog.get_json()["meta"]["snapshot_ref"] == catalog_snap
    create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="trial-create-prebind-02")

    # 已保存方案是冻结归档：新增无关批次、修改零件、发布新计划或新建草稿后带原 snapshot_ref 续读保持 200 OK 且数据不变。
    kept_scenario = client.get(f"/api/workbench/v1/trial/scenarios/{saved['scenario_ref']}?snapshot_ref={scenario_snap}")
    assert kept_scenario.status_code == 200, kept_scenario.get_json()
    assert kept_scenario.get_json()["meta"]["snapshot_ref"] == scenario_snap
    assert kept_scenario.get_json()["data"] == scenario_res["data"]

    missing_ref = "f" * 48
    assert client.get(f"/api/workbench/v1/trial/drafts/{missing_ref}?snapshot_ref={draft_snap}").status_code == 404
    assert client.get(f"/api/workbench/v1/trial/scenarios/{missing_ref}?snapshot_ref={scenario_snap}").status_code == 404

    def forbid(*args, **kwargs):
        raise AssertionError("Stale snapshot_ref must be rejected before heavy projection or catalog iteration")

    monkeypatch.setattr(trial_service, "saved_capture", forbid)
    monkeypatch.setattr(trial_service, "live_context", forbid)
    monkeypatch.setattr(projection, "trial_capacity", forbid)
    monkeypatch.setattr(trial_service, "trial_capacity", forbid)
    monkeypatch.setattr(trial_catalog, "_bounded_page", forbid)

    stale_draft = client.get(f"/api/workbench/v1/trial/drafts/{draft['draft_ref']}?snapshot_ref={draft_snap}")
    assert stale_draft.status_code == 409
    assert stale_draft.get_json()["error"]["code"] == "snapshot_stale"

    stale_catalog = client.get(f"/api/workbench/v1/trial/drafts?snapshot_ref={catalog_snap}")
    assert stale_catalog.status_code == 409
    assert stale_catalog.get_json()["error"]["code"] == "snapshot_stale"


def test_http_draft_read_and_change_read_trial_source_state_once(trial_case, monkeypatch):
    from core.services.workbench.facts import production_capture, source_revisions

    case = trial_case
    draft = create(case, official(case))
    client = api(case)
    calls, matched = Counter(), []
    original_select = source_revisions.select_source_revisions
    original_matches = production_capture.ProductionFactsCapture.matches_admitted

    def select(conn, keys):
        calls["revisions"] += 1
        return original_select(conn, keys)

    def matches(capture, archived):
        matched.append(original_matches(capture, archived))
        return matched[-1]

    monkeypatch.setattr(source_revisions, "select_source_revisions", select)
    monkeypatch.setattr(production_capture.ProductionFactsCapture, "matches_admitted", matches)
    read = client.get(BASE + "/drafts/" + draft["draft_ref"])
    assert read.status_code == 200, read.get_json()
    # 读快照绑定、现场快照与 live_context 共用本事务这一次读到的试调来源修订。
    assert calls == {"revisions": 1}
    # 现场快照只留准入存档记下的那组修订键：现场没变就照样认作与准入一致（预填整表，不报现场已变）。
    assert matched and all(matched)
    data = read.get_json()["data"]
    assert all(item["code"] != "trial_facts_changed" for item in data["validation"]["issues"])
    calls.clear()
    matched.clear()
    changed = change(case, data)
    assert changed["data"]["validation"]["constraints_status"] == "valid", changed["data"]["validation"]
    assert calls == {"revisions": 1} and matched and all(matched)


def test_saved_scenario_and_draft_dtos_isolate_in_process_caches_on_mutation(trial_case):
    from copy import deepcopy

    case = trial_case
    draft = create(case)
    saved = service(case.conn).save(
        draft["draft_ref"], {"name": "Isolated scenario"}, draft["write_context"]["write_token"], "trial-save-isolate-01"
    )["data"]
    scenario_ref = saved["scenario_ref"]
    draft_ref = draft["draft_ref"]

    scen_first = read_scenario(case.conn, scenario_ref)
    scen_expected = deepcopy(scen_first)
    scen_first["tasks"][0]["process_label"] = "POLLUTED"
    scen_first["tasks"][0]["data_gaps"].append({"field": "polluted"})
    scen_first["tasks"][0]["hours"]["total_hours"] = -999
    scen_first["tasks"][0]["operation_effort"]["before"]["evidence_source"]["display_name"] = "POLLUTED"
    scen_first["comparison"]["batches"][0]["part_name"] = "POLLUTED"
    scen_first["comparison"]["delivery_summary"]["overdue_count"] = 99999
    scen_first["capacity"]["resources"][0]["arranged_hours"] = -999
    scen_first["capacity"]["resource_common"]["cohort"].clear()
    scen_first["resources"]["machines"][0]["label"] = "POLLUTED"
    if scen_first["validation"]["issues"]:
        scen_first["validation"]["issues"][0]["message"] = "POLLUTED"
    scen_first["validation"]["issues"].append({"code": "polluted"})
    scen_first["base"]["plan_ref"] = "0" * 48
    scen_first["base_identity"]["display_name"] = "POLLUTED"
    scen_first["scope"]["selection"] = "POLLUTED"
    assert scen_first["capacity"]["resources"][0]["calendar"]["source"]["source_ref"] == {
        "kind": "trial_draft",
        "draft_ref": draft_ref,
    }
    if type(scen_first["operation_effort"]) is dict:
        scen_first["operation_effort"]["polluted"] = True

    scen_second = read_scenario(case.conn, scenario_ref)
    assert scen_second == scen_expected

    draft_first = read_draft(case.conn, draft_ref)
    draft_expected = deepcopy(draft_first)
    assert draft_first["capacity"]["resources"][0]["calendar"]["source"]["source_ref"] == {
        "kind": "trial_draft",
        "draft_ref": draft_ref,
    }
    draft_first["base"]["plan_ref"] = "0" * 48
    draft_first["base_identity"]["display_name"] = "POLLUTED"
    draft_first["scope"]["selection"] = "POLLUTED"
    draft_first["capacity"]["resources"][0]["calendar"]["source"]["source_ref"]["draft_ref"] = "POLLUTED"
    if draft_first["validation"]["issues"]:
        draft_first["validation"]["issues"][0]["message"] = "POLLUTED"
    draft_first["validation"]["issues"].append({"code": "polluted"})
    draft_first["validation_at_last_write"]["issues"].append({"code": "polluted"})
    draft_first["tasks"][0]["operation_effort"]["before"]["evidence_source"]["display_name"] = "POLLUTED"
    if type(draft_first["tasks"][0].get("execution_at_creation")) is dict:
        draft_first["tasks"][0]["execution_at_creation"]["data_gaps"].append({"code": "polluted"})
    if type(draft_first.get("operation_effort")) is dict and draft_first["operation_effort"].get("items"):
        draft_first["operation_effort"]["items"][0]["data_gaps"].append({"code": "polluted"})

    draft_second = read_draft(case.conn, draft_ref)
    assert draft_second == draft_expected
    assert draft_second["base_identity"]["display_name"] != "POLLUTED"
    assert draft_second["capacity"]["resources"][0]["calendar"]["source"]["source_ref"]["draft_ref"] == draft_ref
    assert (
        draft_second["capacity"]["resources"][0]["calendar"]["days"][0]["source"]["source_ref"]["draft_ref"]
        == draft_ref
    )


def test_trial_preview_and_live_validation_skip_full_archive_and_reuse_validated_intervals(trial_case, monkeypatch):
    from core.services.workbench.trial import adoption_validation

    case = trial_case
    intent = official(case)
    draft = create(case, intent)
    draft_ref = draft["draft_ref"]
    saved = service(case.conn).save(
        draft_ref, {"name": "Interval reuse scenario"}, draft["write_context"]["write_token"], "trial-save-interval-01"
    )["data"]

    from core.services.workbench.trial import validation

    interval_builds = []
    schedule_row_inputs = []
    orig_build_intervals = validation.build_trial_intervals
    orig_schedule_rows = adoption_validation.schedule_rows

    def tracked_build_intervals(*args, **kwargs):
        built = orig_build_intervals(*args, **kwargs)
        interval_builds.append(built["current_by_row"])
        return built

    def tracked_schedule_rows(rows, intervals_by_row):
        schedule_row_inputs.append(intervals_by_row)
        return orig_schedule_rows(rows, intervals_by_row)

    with monkeypatch.context() as patch:
        patch.setattr(validation, "build_trial_intervals", tracked_build_intervals)
        patch.setattr(adoption_validation, "schedule_rows", tracked_schedule_rows)
        evidence = adoption_validation.validate_trial_adoption(
            case.conn, saved["scenario_ref"]
        )
    assert len(interval_builds) == 1 and len(schedule_row_inputs) == 1
    assert schedule_row_inputs[0] is interval_builds[0] and len(interval_builds[0]) > 0
    assert len(evidence.outcome.validated_payload.schedule_rows) == len(interval_builds[0])

    # Advance a live table revision (e.g. part name change) so archive match is False.
    case.conn.execute("UPDATE Parts SET part_name='Updated Part Name' WHERE part_no='P1'")
    case.conn.commit()

    previewed = service(case.conn).preview_create(intent)
    assert "plan_ref" in previewed["base"] and "tasks_complete" not in previewed
    loaded = read_draft(case.conn, draft_ref)
    assert loaded["draft_ref"] == draft_ref


def test_corrupted_draft_row_end_time_is_rejected_as_damaged_draft_storage(trial_case):
    from core.models.workbench_trial_codec import dump
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = trial_case
    op2_id = case.operation(seq=2, setup_hours=0, unit_hours=1)
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": op2_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T11:00:00",
            },
        ],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}})
    draft_ref = draft["draft_ref"]

    raw_current = load_object(
        case.conn.execute(
            "SELECT current_json FROM WorkbenchTrialRows WHERE draft_ref=? AND ordinal=0",
            (draft_ref,),
        ).fetchone()[0]
    )
    assert isinstance(raw_current, dict)
    raw_current["end"] = "2026-09-09Tbad"
    case.conn.execute(
        "UPDATE WorkbenchTrialRows SET current_json=? WHERE draft_ref=? AND ordinal=0",
        (dump(raw_current), draft_ref),
    )
    case.conn.commit()

    # 草稿行（current_json）是存储副本：起止读不出就是存储损坏，在试调行起止的唯一读边界拒收，不当成可提示的校验问题。
    with pytest.raises(WorkbenchCommandRejected) as caught:
        read_draft(case.conn, draft_ref)
    assert (caught.value.code, caught.value.status) == ("trial_snapshot_invalid", 409)


_TRIAL_EXPORT_PROGRAM = r"""
const w = h.runtime, { path, before, after } = sourceData;
w.ReactDOM = { createPortal: element => element };
w.localStorage = h.memoryStorage(); w.sessionStorage = h.memoryStorage();
// 浏览器下载面：transport.saveBlob 交出的对象原样留下，读回文件内容。
const blobs = [];
w.URL = class extends URL { static createObjectURL(blob) { blobs.push(blob); return 'blob:trial-' + blobs.length; } static revokeObjectURL() {} };
w.document.createElement = () => ({ click() {}, remove() {} }); w.document.body.appendChild = () => {};
// 试调读取经真实的 TrialAPI、transport 与 TrialContract；网络应答依次取下面排好的答案。
const answers = [() => before];
h.serve({ ['GET ' + path]: () => answers.shift()() });
// 甘特、结果表和详情只负责展示（甘特要量真实 DOM），这里换成占位；导出、读取和页面状态都是真实模块。
h.setStubs({ 'TrialGantt.jsx': 'trial-gantt', 'TrialDetails.jsx': 'trial-details', 'TrialResults.jsx': { Summary: 'trial-summary', Results: 'trial-results' } });
const { TrialWorkspaceSession } = h.module('TrialWorkspace.jsx');
const page = h.mount(TrialWorkspaceSession, { initialTarget: { draft_ref: before.data.draft_ref }, onNavigate() {}, renderAdoption: () => null, onTargetChange() {} });
await page.settle();
const button = (tree, label) => h.walk(tree).find(node => node.type === 'button' && (node.props['aria-label'] === label || h.text(node) === label));
const downloads = tree => ['下载 CSV（方案对比）', '下载 CSV（准备需求）', '下载 CSV（工种切换）', '下载 JSON（原始数据）'].map(label => button(tree, label));
const exported = async () => JSON.parse(await blobs.at(-1).text());
const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
const waiting = '试调内容还没有重新读到，读到后才能导出。';
// 打开导出弹窗后再刷新：弹窗留着，但旧草稿不能再下载。
click(button(page.update(), '导出'));
assert(downloads(page.update()).every(node => node.props.disabled === false));
let release;
answers.push(() => new Promise((resolve, reject) => { release = { resolve, reject }; }));
click(button(page.update(), '刷新当前试调'));
let tree = await page.settle();
for (const node of downloads(tree)) assert.strictEqual(node.props.disabled, true, 'A pending refresh blocks every download in the open dialog');
assert.strictEqual(button(tree, '导出').props['data-wb-disabled-reason'], waiting);
assert(h.text(tree).includes(waiting));
assert.strictEqual(blobs.length, 0);
// 刷新失败：页面仍显示上次内容，导出照样拦住。
release.resolve(h.route.json(h.route.failure('storage_failure', '试调草稿没有读出来。', { retryable: true }), 500));
tree = await page.settle();
assert(h.text(tree).includes('试调草稿没有读出来。'));
for (const node of downloads(tree)) assert.strictEqual(node.props.disabled, true, 'A failed refresh does not export the retained draft');
assert.strictEqual(button(tree, '导出').props['data-wb-disabled-reason'], waiting);
// 读到新结果后，同一个弹窗导出的是新内容。
answers.push(() => after);
click(button(tree, '刷新当前试调'));
tree = await page.settle();
assert(downloads(tree).every(node => node.props.disabled === false) && !h.text(tree).includes(waiting));
click(downloads(tree)[3]);
await page.settle();
assert.strictEqual(blobs.length, 1);
const saved = await exported();
assert.strictEqual(saved.tasks[0].start, after.data.tasks[0].start);
assert.notStrictEqual(saved.tasks[0].start, before.data.tasks[0].start);
page.unmount();
return { exported_start: saved.tasks[0].start };
"""


def test_trial_export_reads_only_the_current_result_while_refreshing(trial_case):
    case = trial_case
    client = api(case)
    draft = create(case)
    path = BASE + "/drafts/" + draft["draft_ref"]
    before = client.get(path).get_json()
    assert change(case, draft)["ok"] is True
    after = client.get(path).get_json()
    assert before["data"]["tasks"][0]["start"] != after["data"]["tasks"][0]["start"]
    result = run_current_js(_TRIAL_EXPORT_PROGRAM, {"path": path, "before": before, "after": after})
    assert result["result"]["exported_start"] == after["data"]["tasks"][0]["start"]


def test_adoption_check_of_scenario_on_older_official_version_answers_stale_before_any_row_or_ledger_read(
    trial_case, monkeypatch
):
    """正式计划已换版本时，采用预检只点查方案头、库内草稿准入记下的基准版本和当前版本号就返回 snapshot_stale：
    不读整行草稿头、不解码准入、不核对准入存档，也不读草稿行、方案行、活表整表和执行台账，范围外报工即使超过
    保护上限也不抢先报 413。"""
    from core.services.workbench.facts import trial_policy
    from core.services.workbench.run import reported_execution
    from core.services.workbench.trial import adoption_validation
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
    from tests.workbench.trial_adoption_support import service as adoption_service

    case = trial_case
    # B1 的工序是 3 件 × 1 小时：各版正式计划都按真实的 3 小时排。
    case.plan(1, [case.op_id], end="2026-09-09T11:00:00")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="stale-version-trial-create")
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Saved on version 1"},
                                    draft["write_context"]["write_token"], "stale-version-trial-save-1")["data"]
    from tests.workbench.execution_ledger_support import publish_official_plan

    # 另一批在不重叠的 M2/O2 上排进第 2 版（B1 仍在自己的 M1/O1）并报完整批，随次日起排的第 3 版整批结案退出：它成了来源窗口里的范围外报工。
    case.batch("B9")
    outside = case.operation("B9", machine_id="M2", operator_id="O2", unit_hours=1)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
        {"op_id": outside, "machine_id": "M2", "operator_id": "O2",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(2, outside), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert reported["result"] == "committed", reported
    case.plan(3, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")
    monkeypatch.setattr(reported_execution, "MAX_WINDOW_OPERATIONS", 0)

    def forbid(*args, **kwargs):
        raise AssertionError("A stale official version must be answered before reading rows, tables or the ledger")

    monkeypatch.setattr(WorkbenchTrialRepository, "scenario_header", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "scenario_archives", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "draft_admission_header", forbid)
    monkeypatch.setattr(trial_policy, "validate_production_archive", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "draft_rows", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "iter_scenario_rows", forbid)
    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", forbid)
    monkeypatch.setattr(adoption_validation, "ledger_read_snapshot", forbid)

    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["snapshot_stale"]


def test_trial_catalog_sql_pagination_out_of_range_and_row_cap(trial_case, monkeypatch):
    from datetime import datetime

    from core.services.workbench.trial import catalog as trial_catalog
    from core.services.workbench.trial import service as trial_service
    from web.public_token_registry import PublicTokenIssuer
    from web.runtime_host import install_wall_clock, wall_clock

    case = trial_case
    intent = official(case)
    plan_ref = intent["base"]["plan_ref"]
    drafts = [create(case, intent, key=f"trial-catalog-create-0{index}") for index in range(1, 4)]
    client = api(case)
    statements = []
    tracing = False

    @case.app.before_request
    def trace_sql():
        if tracing:
            g.db.set_trace_callback(statements.append)

    real_new_ref = trial_service.new_ref

    def scenario_then_real_refs(scenario_ref):
        yield scenario_ref
        while True:
            yield real_new_ref()

    scenario_by_draft = {}
    original_clock = wall_clock(case.app)
    install_wall_clock(case.app, lambda: datetime(2026, 9, 10, 12, 5, 0))
    try:
        saved_refs = []
        for index, (draft, forced_scenario_ref) in enumerate(zip(drafts[:2], ("b" * 48, "a" * 48)), 1):
            with monkeypatch.context() as save_patch:
                save_patch.setattr(trial_service, "new_ref", scenario_then_real_refs(forced_scenario_ref).__next__)
                save_res = client.post(
                    f"{BASE}/drafts/{draft['draft_ref']}/save",
                    json={
                        "request_key": f"trial-catalog-save-0{index}",
                        "write_token": draft["write_context"]["write_token"],
                        "input": {"name": f"Catalog scenario {index}"},
                    },
                )
            assert save_res.status_code == 200, save_res.get_json()
            scenario_ref = save_res.get_json()["data"]["scenario_ref"]
            saved_refs.append(scenario_ref)
            scenario_by_draft[draft["draft_ref"]] = scenario_ref
    finally:
        install_wall_clock(case.app, original_clock)

    assert saved_refs == ["b" * 48, "a" * 48]
    assert [
        row[0] for row in case.conn.execute("SELECT saved_at FROM WorkbenchTrialScenarios").fetchall()
    ] == ["2026-09-10T12:05:00", "2026-09-10T12:05:00"]
    expected_saved_draft_refs = [
        r[0]
        for r in case.conn.execute(
            "SELECT draft_ref FROM WorkbenchTrialDrafts WHERE status='saved' ORDER BY updated_at DESC, draft_ref ASC"
        ).fetchall()
    ]
    expected_scenario_refs = [saved_refs[1], saved_refs[0]]

    issued = 0
    original_issue = PublicTokenIssuer.issue_bound_with_expiry

    def track_issue(self, binding, *, key):
        nonlocal issued
        issued += 1
        return original_issue(self, binding, key=key)

    monkeypatch.setattr(PublicTokenIssuer, "issue_bound_with_expiry", track_issue)

    full_drafts = client.get(BASE + "/drafts?page=1&size=20")
    assert full_drafts.status_code == 200
    expected_draft_refs = [item["draft_ref"] for item in full_drafts.get_json()["data"]["items"]]
    assert expected_draft_refs == expected_saved_draft_refs + [drafts[2]["draft_ref"]]

    tracing = True
    try:
        page1_res = client.get(BASE + "/drafts?page=1&size=2")
        page2_res = client.get(BASE + "/drafts?page=2&size=2")
        saved_only_res = client.get(BASE + "/drafts?status=saved&page=1&size=2")
        scen_page1_res = client.get(BASE + "/scenarios?page=1&size=1")
        scen_page2_res = client.get(BASE + "/scenarios?page=2&size=1")
        scen_by_base_res = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={plan_ref}&page=1&size=2")
        empty_page_res = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={'0' * 48}&page=1&size=2")
    finally:
        tracing = False

    assert all(
        res.status_code == 200
        for res in (page1_res, page2_res, saved_only_res, scen_page1_res, scen_page2_res, scen_by_base_res, empty_page_res)
    )
    page1_body = page1_res.get_json()
    page1 = page1_body["data"]
    page2 = page2_res.get_json()["data"]
    saved_only = saved_only_res.get_json()["data"]
    scen_page1 = scen_page1_res.get_json()["data"]
    scen_page2 = scen_page2_res.get_json()["data"]
    scen_by_base = scen_by_base_res.get_json()["data"]
    empty_page = empty_page_res.get_json()["data"]

    assert page1["page"] == {"number": 1, "size": 2, "total": 3, "pages": 2}
    assert page2["page"] == {"number": 2, "size": 2, "total": 3, "pages": 2}
    assert [item["draft_ref"] for item in page1["items"] + page2["items"]] == expected_draft_refs
    assert saved_only["page"] == {"number": 1, "size": 2, "total": 2, "pages": 1}
    assert [item["draft_ref"] for item in saved_only["items"]] == expected_saved_draft_refs
    assert [item["scenario_ref"] for item in saved_only["items"]] == [
        scenario_by_draft[ref] for ref in expected_saved_draft_refs
    ]
    assert scen_page1["page"] == {"number": 1, "size": 1, "total": 2, "pages": 2}
    assert scen_page2["page"] == {"number": 2, "size": 1, "total": 2, "pages": 2}
    assert [item["scenario_ref"] for item in scen_page1["items"] + scen_page2["items"]] == expected_scenario_refs
    assert scen_by_base["page"] == {"number": 1, "size": 2, "total": 2, "pages": 1}
    assert [item["scenario_ref"] for item in scen_by_base["items"]] == expected_scenario_refs
    assert empty_page["items"] == [] and empty_page["page"] == {"number": 1, "size": 2, "total": 0, "pages": 1}
    assert empty_page["state"] == "empty"

    count_sqls = [sql for sql in statements if sql.startswith("SELECT COUNT(*) FROM (SELECT 1 FROM ")]
    page_sqls = [sql for sql in statements if " LIMIT " in sql and " OFFSET " in sql]
    assert len(count_sqls) == 7
    # 空目录只做有界计数，不再发分页明细 SQL。
    assert len(page_sqls) == 6
    # 排序与分页下推到驱动表子查询，再做展示 LEFT JOIN。
    assert all("FROM (SELECT " in sql and " LEFT JOIN " in sql for sql in page_sqls)
    assert all(sql.index(" OFFSET ") < sql.index(" LEFT JOIN ") for sql in page_sqls)
    # drafts 计数直接扫 WorkbenchTrialDrafts，不做 LEFT JOIN；无来源筛选的 scenarios 计数不 JOIN drafts。
    assert any("FROM WorkbenchTrialDrafts d WHERE " in sql and "JOIN" not in sql for sql in count_sqls)
    assert any("FROM WorkbenchTrialScenarios s WHERE 1=1 LIMIT " in sql and "JOIN" not in sql for sql in count_sqls)
    assert any(
        "FROM WorkbenchTrialScenarios s JOIN WorkbenchTrialDrafts d ON d.draft_ref=s.draft_ref" in sql
        for sql in count_sqls
    )

    # 续读有效 snapshot_ref 直接复用预检结果，不再签发新读票。
    issued_before_rebind = issued
    rebound = client.get(f"{BASE}/drafts?page=1&size=2&snapshot_ref={page1_body['meta']['snapshot_ref']}")
    assert rebound.status_code == 200
    assert rebound.get_json()["meta"]["snapshot_ref"] == page1_body["meta"]["snapshot_ref"]
    assert issued == issued_before_rebind

    # 无票 400 / 413 请求在页码与上限校验阶段拒绝，不签发任何读票。
    issued_before_reject = issued
    out_of_range = client.get(BASE + "/drafts?page=3&size=2")
    assert out_of_range.status_code == 400
    assert out_of_range.get_json()["error"]["code"] == "invalid_input"

    empty_out_of_range = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={'0' * 48}&page=2&size=2")
    assert empty_out_of_range.status_code == 400
    assert empty_out_of_range.get_json()["error"]["code"] == "invalid_input"

    monkeypatch.setattr(trial_catalog, "MAX_CATALOG_ROWS", 2)
    too_large = client.get(BASE + "/drafts?page=1&size=2")
    assert too_large.status_code == 413
    assert too_large.get_json()["error"]["code"] == "query_too_large"
    assert issued == issued_before_reject

    # 恰好等于上限（2 条方案）仍允许正常分页返回并签发 1 张读票。
    at_cap = client.get(BASE + "/scenarios?page=1&size=2")
    assert at_cap.status_code == 200
    assert at_cap.get_json()["data"]["page"] == {"number": 1, "size": 2, "total": 2, "pages": 1}
    assert [item["scenario_ref"] for item in at_cap.get_json()["data"]["items"]] == expected_scenario_refs
    assert issued == issued_before_reject + 1


def _catalog_page_plan(conn, scope):
    """The plan of the page query the catalog sends for `scope`: steps inside the paging subquery, and outside it."""
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        WorkbenchTrialCatalogRepository(conn).page_rows(scope, limit=scope.size, offset=(scope.page - 1) * scope.size)
    finally:
        conn.set_trace_callback(None)
    (sql,) = statements
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    subqueries = {node for node, parent, _, detail in rows
                  if parent == 0 and detail.startswith(("CO-ROUTINE", "MATERIALIZE"))}
    inner = [detail for _, parent, _, detail in rows if parent in subqueries]
    outer = [detail for node, parent, _, detail in rows if parent == 0 and node not in subqueries]
    # 子查询之外只扫当页子查询一次，展示关联都按键查找；外层对当页至多 50 行的保序排序保留。
    assert len([detail for detail in outer if detail.startswith("SCAN")]) == 1, rows
    return inner


_ANY_SOURCE = {"base_kind": None, "base_ref": None}
_SOURCE = {"base_kind": "plan_ref", "base_ref": "a" * 48}


def _route_scope(collection, *, status="all", source=_ANY_SOURCE, page=1):
    """The scope the catalog route builds for these query arguments; omitted ones take the route's defaults."""
    return TrialCatalogScope(collection, status=status, page=page, size=20, **source)


_PAGES_IN_INDEX_ORDER = {
    "drafts": (_route_scope("drafts"), "idx_wb_trial_updated"),
    "drafts_next_page": (_route_scope("drafts", page=2), "idx_wb_trial_updated"),
    "drafts_by_status": (_route_scope("drafts", status="saved"), "idx_wb_trial_status"),
    "drafts_by_source": (_route_scope("drafts", source=_SOURCE), "idx_wb_trial_base"),
    "drafts_by_source_and_status": (_route_scope("drafts", status="saved", source=_SOURCE), "idx_wb_trial_base"),
    "scenarios": (_route_scope("scenarios"), "idx_wb_trial_scenario_saved"),
    "scenarios_next_page": (_route_scope("scenarios", page=2), "idx_wb_trial_scenario_saved"),
}


@pytest.mark.parametrize("name", sorted(_PAGES_IN_INDEX_ORDER))
def test_trial_catalog_page_reads_one_index_in_directory_order(schema_conn, name):
    scope, index = _PAGES_IN_INDEX_ORDER[name]
    (driving,) = _catalog_page_plan(schema_conn, scope)
    # 分页子查询只按与目录顺序同向的一条索引取当页，不做临时排序，展示关联都在当页之外。
    assert "USING INDEX " + index in driving and "TEMP B-TREE" not in driving, driving


def test_trial_scenarios_by_source_find_their_drafts_through_the_source_index(schema_conn):
    inner = _catalog_page_plan(schema_conn, _route_scope("scenarios", source=_SOURCE))
    # 方案按来源：先按来源索引找到这一来源的草稿，再对这一小组方案按保存时间排序（排序列与筛选列分在两张表）。
    assert "USING INDEX idx_wb_trial_base (base_kind=? AND base_ref=?)" in inner[0], inner


def test_trial_update_triggers_skip_immutable_archive_columns_and_reject_baseline_mutation():
    """试调草稿与行的可变列更新时，不可变基线触发器（BEFORE UPDATE OF）与来源修订触发器均不读 admission_json / original_json。"""
    import sqlite3

    from core.infrastructure.schema_registry import DDL_SOURCES, SEED_STATEMENT_SOURCES, schema_contract_issues
    from core.infrastructure.schema_structure import SchemaStructure
    from core.infrastructure.sqlite_udf import configure_connection

    conn = sqlite3.connect(":memory:")
    try:
        configure_connection(conn)
        for objects in DDL_SOURCES:
            for ddl in objects().values():
                conn.execute(ddl)
        for seed in SEED_STATEMENT_SOURCES:
            conn.executescript(seed())
        assert schema_contract_issues(SchemaStructure(conn)) == []

        req_create, req_change = "trial-trig-create-01", "trial-trig-change-01"
        draft_ref, base_ref = "a" * 48, "b" * 48
        row_ref, task_ref, src_row = "c" * 48, "d" * 48, "f" * 48
        conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P1', 'Part 1')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('B1', 'P1', 1)")
        conn.execute(
            "INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_name, source) "
            "VALUES (1, 'OP1', 'B1', 1, 'Turning', 'internal')"
        )
        op_ref = conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key='1' AND active=1"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO WorkbenchCommandReceipts(request_key,receipt_ref,action,context_ref,outcome_json,input_json,committed_at_utc)"
            " VALUES (?,?,?,?,?,?,?), (?,?,?,?,?,?,?)",
            (req_create, "1" * 32, "trial.create", base_ref, "{}", "{}", "2026-09-10T04:00:00Z",
             req_change, "2" * 32, "trial.change", draft_ref, "{}", "{}", "2026-09-10T04:01:00Z"),
        )
        conn.execute(
            """INSERT INTO WorkbenchTrialDrafts
               (draft_ref,base_kind,base_ref,admission_json,row_count,revision,status,
                validation_json,created_at,updated_at,local_operator,request_key)
               VALUES (?,'plan_ref',?,?,1,1,'editing','{}','2026-09-10T12:00:00','2026-09-10T12:00:00','op',?)""",
            (draft_ref, base_ref, '{"archive":"' + ("x" * 16384) + '"}', req_create),
        )
        conn.execute(
            """INSERT INTO WorkbenchTrialRows
               (row_ref,task_ref,draft_ref,operation_ref,source_task_ref,source_row_ref,ordinal,original_json,current_json)
               VALUES (?,?,?,?,NULL,?,0,?,'{"v":1}')""",
            (row_ref, task_ref, draft_ref, op_ref, src_row, '{"orig":"' + ("y" * 16384) + '"}'),
        )
        conn.commit()

        trigger_reads = set()
        fired_triggers = set()

        def authorize(action, table, column, _database, trigger_name):
            if trigger_name:
                fired_triggers.add(trigger_name)
                if action == sqlite3.SQLITE_READ and table and column:
                    trigger_reads.add((table, column))
            return sqlite3.SQLITE_OK

        row_update_sql = "UPDATE WorkbenchTrialRows SET current_json='{\"v\":2}' WHERE row_ref=?"
        draft_update_sql = (
            "UPDATE WorkbenchTrialDrafts SET status='editing',revision=revision+1,validation_json='{\"ok\":1}',"
            "updated_at='2026-09-10T12:01:00' WHERE draft_ref=? AND revision=1 AND status='editing'"
        )
        for sql, param in ((row_update_sql, row_ref), (draft_update_sql, draft_ref)):
            bytecode = " ".join(str(row) for row in conn.execute("EXPLAIN " + sql, (param,)))
            assert "wb_trialdrafts_identity" not in bytecode and "wb_trialrows_identity" not in bytecode

        rev_before = conn.execute(
            "SELECT revision FROM WorkbenchSourceRevisions WHERE source_key='trial_records'"
        ).fetchone()[0]
        conn.set_authorizer(authorize)
        conn.execute(row_update_sql, (row_ref,))
        conn.execute(draft_update_sql, (draft_ref,))
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.commit()

        assert not ({"wb_trialdrafts_identity", "wb_trialrows_identity"} & fired_triggers)
        assert ("WorkbenchTrialDrafts", "admission_json") not in trigger_reads
        assert ("WorkbenchTrialRows", "original_json") not in trigger_reads
        rev_after = conn.execute(
            "SELECT revision FROM WorkbenchSourceRevisions WHERE source_key='trial_records'"
        ).fetchone()[0]
        assert rev_after == rev_before + 2

        with pytest.raises(sqlite3.IntegrityError, match="trial baseline is immutable"):
            conn.execute(
                "UPDATE WorkbenchTrialDrafts SET admission_json='{}',revision=revision+1 WHERE draft_ref=?",
                (draft_ref,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="trial baseline is immutable"):
            conn.execute("UPDATE WorkbenchTrialRows SET original_json='{}' WHERE row_ref=?", (row_ref,))
    finally:
        conn.close()


def test_trial_read_scope_rejects_explicit_null_bounds_and_change_uses_returning_revision(trial_case):
    from core.models.workbench_trial import create_input

    base = {"plan_ref": "a" * 48}
    for bad in (
        {"range_start": None, "range_end": None},
        {"range_start": None, "range_end": "2026-09-10T00:00:00"},
        {"range_start": "2026-09-09T00:00:00", "range_end": None},
    ):
        with pytest.raises(WorkbenchCommandRejected) as exc:
            create_input({"base": base, "scope": bad})
        assert (exc.value.code, exc.value.status) == ("invalid_input", 400)

    draft = create(trial_case, official(trial_case))
    traced = []
    trial_case.conn.set_trace_callback(traced.append)
    try:
        updated = change(trial_case, draft, key="trial-returning-rev-0001")["data"]
    finally:
        trial_case.conn.set_trace_callback(None)
    assert len(updated["change_history"]) == 1
    assert (
        trial_case.conn.execute(
            "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        == 2
    )
    upper = [" ".join(sql.split()).upper() for sql in traced]
    assert any("UPDATE WORKBENCHTRIALDRAFTS" in sql and "RETURNING REVISION" in sql for sql in upper), upper
    assert not any(sql.startswith("SELECT REVISION FROM WORKBENCHTRIALDRAFTS") for sql in upper), upper
