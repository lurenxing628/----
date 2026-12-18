"""Real draft and scenario persistence, lossless restoration and exact refs."""

import sqlite3
from collections import Counter
from datetime import datetime
from types import SimpleNamespace

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_trial_catalog import TrialCatalogScope
from core.models.workbench_trial_codec import dump, load_object
from core.services.workbench.facts.trial_policy import load_scenario_with_resources
from data.repositories.workbench_trial_catalog_repo import WorkbenchTrialCatalogRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests._support.gantt_current_js import run_current_js
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.trial_support import (
    BASE,
    api,
    assert_legacy_retained,
    candidate,
    change,
    changed,
    connect,
    create,
    official,
    read_draft,
    read_scenario,
    service,
    snapshot,
    written_draft,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case


def adopted_official(case):
    """真实排产 B1 并正式采用为第一版正式计划，返回从它建试调的来源。"""
    candidate_ref = candidate(case)["base"]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(candidate_ref)
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopter.adopt(candidate_ref, preview["write_context"]["write_token"], "trial-lifecycle-official-adopt", INTENT)
    return {"base": {"plan_ref": case.plan_ref(1)}}


@pytest.mark.parametrize("kind", ["official", "candidate"])
def test_complete_create_change_save_and_reopen(trial_case, kind):
    """正式来源是真实采用的第一版正式计划，候选来源是没有采用的排产候选：建试调、把 B1 改到 M2/O2 的 13–16 点、另开连接
    读回、保存、重新打开。时间、设备人员、工时、行身份都保留，方案换新身份，保存后的归档不随改名漂移，旧写票被拒。"""
    case = trial_case
    intent = adopted_official(case) if kind == "official" else candidate(case)
    before = snapshot(case.conn)
    draft = create(case, intent)
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert set(draft["validation"]) == {"constraints_status", "issues"}
    # 创建时按本事务现场表投影，重新打开时按草稿存档投影：两条来源经同一读接口得到同一产能与基础方案身份。
    reopened = read_draft(case.conn, draft["draft_ref"])
    assert reopened["capacity"] == draft["capacity"] and reopened["base_identity"] == draft["base_identity"]
    updated = changed(case, draft)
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
        saved = written_scenario(service(conn), service(conn).save(
            draft["draft_ref"],
            {"name": "Saved trial"},
            restored["write_context"]["write_token"],
            "trial-save-0000000001",
        ))
        assert saved["scenario_ref"] != draft["draft_ref"]
        assert saved["tasks"][0]["task_ref"] != task["task_ref"]
        after_save = read_draft(conn, draft["draft_ref"])
        assert after_save["status"] == "editing" and after_save["write_context"]["write_token"] is not None
        assert conn.execute(
            "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0] == 2
        discarded = service(conn).discard(
            draft["draft_ref"],
            {"confirm": True},
            after_save["write_context"]["write_token"],
            "trial-discard-after-save-01",
        )["data"]
        assert discarded["status"] == "discarded"
        closed = read_draft(conn, draft["draft_ref"])
        assert closed["status"] == "discarded" and closed["write_context"]["write_token"] is None
        with pytest.raises(WorkbenchCommandRejected) as stale_closed:
            service(conn).discard(
                draft["draft_ref"],
                {"confirm": True},
                restored["write_context"]["write_token"],
                "trial-discard-after-discard-01",
            )
        assert (stale_closed.value.code, stale_closed.value.status) == ("stale_write", 409)
    finally:
        conn.close()
    after = snapshot(case.conn)
    assert_legacy_retained(
        {k: v for k, v in before.items() if k != "WorkbenchPlanImpacts"},
        {k: v for k, v in after.items() if k != "WorkbenchPlanImpacts"},
    )
    assert case.conn.execute(
        "SELECT COUNT(*) FROM WorkbenchPlanImpacts WHERE target_kind='trial_scenario' AND target_ref=?",
        (saved["scenario_ref"],),
    ).fetchone()[0] == len(saved["impacts"])
    repo = WorkbenchTrialRepository(case.conn)
    stored_archives = repo.scenario_archives(saved["scenario_ref"])
    assert "resources_json" in stored_archives
    raw_archive = load_object(stored_archives["snapshot_json"])
    assert not (
        {"tasks", "capacity", "change_history", "resources", "impacts", "impact_summary", "time_scope", "comparison"}
        & set(raw_archive["snapshot"])
    )
    archive_only = {"freeze_policy", "unplanned_execution", "continuation_tails", "merged_cycles"}
    assert archive_only | {"frozen_operation_refs"} <= set(raw_archive["snapshot"])
    assert "frozen_operation_refs" in saved and archive_only.isdisjoint(saved)
    assert {"preparation_common", "changeovers", "changeover_reason", "changeover_common"} <= set(saved["comparison"])
    stored_resources = load_object(stored_archives["resources_json"])
    assert set(stored_resources) == {"machines", "operators", "authorizations", "op_types"}
    # 任务载荷存保存时现场执行状态、保护判定及三项血缘身份；现安排存在方案行自身列上，原工作是它出自的草稿行
    # （source_row_ref）的原样，读回时按它联查。
    assert all(
        set(load_object(row["payload_json"])) == {"execution", "locked", "draft_task_ref", "origin_row_ref", "origin_task_ref"}
        for row in repo.iter_scenario_rows(saved["scenario_ref"])
    )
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
        assert {"run_ref", "identity"} <= set(admission["source"]) and "candidate_ref" not in admission["source"]
        assert admission["source"]["identity"]["candidate_ref"] and "dispositions" not in admission["source"]

    # Post-save resource renames must never drift a reopened saved scenario.
    case.conn.execute("UPDATE Machines SET name='Post-save Lathe 2' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Post-save Operator 2' WHERE operator_id='O2'")
    case.conn.commit()
    reopened_saved = read_scenario(case.conn, saved["scenario_ref"])
    assert reopened_saved == saved
    assert "frozen_operation_refs" in reopened_saved and archive_only.isdisjoint(reopened_saved)


def test_compact_scenario_codec_round_trips_stored_fragments_and_enforces_byte_limit(monkeypatch):
    from datetime import date

    from core.models import workbench_trial_scenario_archive as codec

    # 方案头存保存自己的紧凑字段；任务载荷存保存时现场执行状态、保护判定与三项血缘身份；现安排存在方案行自身列上，
    # 原工作是它出自的草稿行（source_row_ref）的原样，读回时按它联查（这里由各行的 original_json 交出）。
    archive_tasks = [
        {"execution": {"remark": "保存任务正文" * 40, "sequence": index}, "locked": False} for index in range(1, 5)
    ]
    scenario_rows = [
        {
            "row_ref": format(index, "048x"),
            "task_ref": format(100 + index, "048x"),
            "operation_ref": format(300 + index, "048x"),
            "ordinal": index - 1,
            "original": {"source_basis_kind": "planned", "seq": index},
            "current": {
                "machine_ref": format(400 + index, "048x"),
                "operator_ref": format(500 + index, "048x"),
                "machine_id": f"M{index}",
                "operator_id": f"O{index}",
                "start": "2026-09-09T08:00:00",
                "end": "2026-09-09T11:00:00",
            },
            "draft_row_ref": format(200 + index, "048x"),
            "draft_task_ref": format(600 + index, "048x"),
            "source_row_ref": format(700 + index, "048x"),
            "source_task_ref": format(800 + index, "048x"),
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
    metadata = {
        "name": "中文试调",
        "saved_date": date(2026, 10, 15),
        "binary": b"\x00\xff",
        "operation_effort": effort,
        "unplanned_operations": [{"operation_ref": "op1"}],
        "frozen_operation_refs": [],
        "freeze_policy": {"hold_window": None}, "continuation_tails": {}, "merged_cycles": {},
        "unplanned_execution": {format(900, "048x"): {"execution_state": "unreported"}},
    }
    resources_json, resources_bytes = codec.encode_scenario_resources(resources_data)
    encoded = codec.encode_scenario(metadata, archive_tasks, scenario_rows, resources_bytes=resources_bytes)
    total_bytes = (
        len(encoded.header.encode("utf-8"))
        + resources_bytes
        + sum(len(row.current_json.encode("utf-8")) + len(row.payload_json.encode("utf-8")) for row in encoded.rows)
    )
    expected_compact = {**metadata, "tasks": archive_tasks}
    repo = SimpleNamespace(
        conn=None,
        scenario_archives=lambda _ref: {
            "snapshot_json": encoded.header,
            "resources_json": resources_json,
        },
        iter_scenario_rows=lambda _ref: [
            {
                "row_ref": row.row_ref,
                "task_ref": row.task_ref,
                "source_row_ref": row.source_row_ref,
                "ordinal": row.ordinal,
                "operation_ref": row.operation_ref,
                "original_json": dump(source["original"]),
                "current_json": row.current_json,
                "payload_json": row.payload_json,
            }
            for row, source in zip(encoded.rows, scenario_rows)
        ],
    )
    loaded = load_scenario_with_resources(repo, "saved")
    assert loaded[0] == expected_compact and loaded[1] == scenario_rows
    monkeypatch.setattr(codec, "MAX_TRIAL_BYTES", total_bytes)
    assert load_scenario_with_resources(repo, "saved")[0] == expected_compact

    def redundant(*args, **kwargs):
        raise AssertionError("Canonical stored fragments already own their text and task bodies")

    with monkeypatch.context() as read:
        read.setattr(codec, "encode_trial_text", redundant)
        assert load_scenario_with_resources(repo, "saved")[0] == expected_compact
    monkeypatch.setattr(codec, "MAX_TRIAL_BYTES", total_bytes - 1)
    for operation in (
        lambda: codec.encode_scenario(metadata, archive_tasks, scenario_rows, resources_bytes=resources_bytes),
        lambda: load_scenario_with_resources(repo, "saved"),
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
    read = client.get(BASE + "/drafts/" + response.get_json()["data"]["draft_ref"])
    assert read.status_code == 200, read.get_json()
    draft = read.get_json()["data"]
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


@pytest.mark.parametrize("drifts", [1, 2], ids=["one_drift_rereads", "two_drifts_stale"])
def test_http_draft_read_reruns_once_when_its_late_read_meets_a_concurrent_commit(trial_case, monkeypatch, drifts):
    """读草稿：安排挪到来源窗口（09-09 起）之前时，核对按最早一行在读事实那次的写入标记上补读范围外实占；补读前另一
    连接提交了一段压在挪动后安排上的停机。撞上一次就整轮重读一次，照常 200 并按新读到的停机报 machine_downtime；连撞
    两轮就 409 snapshot_stale。"""
    from core.services.workbench.run.preflight_facts import LivePreflightFacts
    from core.shared.local_datetime import datetime_to_us

    case = trial_case
    draft = changed(case, create(case, official(case)), start="2026-09-08T13:00:00", machine="M2", operator="O2")
    assert (draft["tasks"][0]["start"], draft["tasks"][0]["end"]) == ("2026-09-08T13:00:00", "2026-09-08T16:00:00")
    assert "machine_downtime" not in {item["code"] for item in draft["validation"]["issues"]}, draft["validation"]
    client = api(case)
    writer = connect(case.path)
    late_reads = []
    real_read_at_stamp = LivePreflightFacts.read_at_stamp

    def downtime_committed_before_late_read(facts, reader):
        late_reads.append(facts.conn.in_transaction)
        if len(late_reads) <= drifts:
            minute = 10 * len(late_reads)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
                "reason_code,status) VALUES ('M2','machine','M2',?,?,?,?,'maintenance','active')",
                (f"2026-09-08 13:{minute:02d}:00", f"2026-09-08 13:{minute + 5:02d}:00",
                 datetime_to_us(datetime(2026, 9, 8, 13, minute)), datetime_to_us(datetime(2026, 9, 8, 13, minute + 5))),
            )
            writer.commit()
        return real_read_at_stamp(facts, reader)

    monkeypatch.setattr(LivePreflightFacts, "read_at_stamp", downtime_committed_before_late_read)
    try:
        res = client.get(f"{BASE}/drafts/{draft['draft_ref']}")
    finally:
        writer.close()
    # 每轮都在核对阶段、命令连接没有事务时补读范围外实占。第一轮停机随存档整表读到，不另补读；重读那轮停机表已被
    # 并发提交改过、存档不再覆盖它，才在同一写入标记上补读一次停机（连撞两轮时第二轮在补读实占时就已过期）。
    assert late_reads == [False] * (3 if drifts == 1 else 2), late_reads
    if drifts == 1:
        assert res.status_code == 200, res.get_json()
        assert "machine_downtime" in {item["code"] for item in res.get_json()["data"]["validation"]["issues"]}
    else:
        assert res.status_code == 409, res.get_json()
        assert res.get_json()["error"]["code"] == "snapshot_stale"
    assert case.conn.execute("SELECT COUNT(*) FROM MachineDowntimes").fetchone()[0] == drifts


def test_http_trial_reads_and_catalogs_prebind_snapshot_before_heavy_projections(trial_case, monkeypatch):
    from core.services.workbench.trial import catalog as trial_catalog
    from core.services.workbench.trial import projection, scenario_build, scenario_view

    case = trial_case
    draft = create(case)
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft["draft_ref"], {"name": "Prebind scenario"}, draft["write_context"]["write_token"], "trial-save-prebind-01"
    ))
    client = api(case)

    draft_res = client.get("/api/workbench/v1/trial/drafts/" + draft["draft_ref"]).get_json()
    scenario_res = client.get("/api/workbench/v1/trial/scenarios/" + saved["scenario_ref"]).get_json()
    assert scenario_res["data"]["comparison"] == saved["comparison"]
    assert {"preparation_common", "changeovers", "changeover_reason", "changeover_common"} <= set(
        scenario_res["data"]["comparison"]
    )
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

    monkeypatch.setattr(scenario_build, "saved_capture", forbid)
    monkeypatch.setattr(scenario_build, "read_live_context", forbid)
    monkeypatch.setattr(projection, "trial_capacity", forbid)
    monkeypatch.setattr(scenario_view, "trial_capacity", forbid)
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
    # 读快照绑定、现场快照与 read_live_context 共用本事务这一次读到的试调来源修订。
    assert calls == {"revisions": 1}
    # 现场快照只留准入存档记下的那组修订键：现场没变就照样认作与准入一致（整表按首次读取从准入归档取，不报现场已变）。
    assert matched and all(matched)
    data = read.get_json()["data"]
    assert all(item["code"] != "trial_facts_changed" for item in data["validation"]["issues"])
    calls.clear()
    matched.clear()
    receipt = change(case, data)
    assert receipt["result"] == "committed", receipt
    assert calls == {"revisions": 1} and matched and all(matched)
    reread = read_draft(case.conn, data["draft_ref"])
    assert reread["validation"]["constraints_status"] == "valid", reread["validation"]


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
    scen_first["impacts"][0]["part_name"] = "POLLUTED"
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


def test_trial_preview_and_live_validation_skip_full_archive(trial_case, monkeypatch):
    """预览建稿与读草稿（现场核对）按需读表，不构造运行归档；只有真的落库的建稿才归档。"""
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.trial import adoption_validation

    case = trial_case
    intent = official(case)
    draft = create(case, intent)
    draft_ref = draft["draft_ref"]
    saved = written_scenario(service(case.conn), service(case.conn).save(
        draft_ref, {"name": "Interval reuse scenario"}, draft["write_context"]["write_token"], "trial-save-interval-01"
    ))
    evidence, _stamp = adoption_validation.validate_trial_adoption(
        case.conn, saved["scenario_ref"], clock=lambda: datetime(2026, 9, 10, 12)
    )
    assert len(evidence.payload.schedule_rows) == len(saved["tasks"]) > 0

    # Advance a live table revision (e.g. part name change) so archive match is False.
    case.conn.execute("UPDATE Parts SET part_name='Updated Part Name' WHERE part_no='P1'")
    case.conn.commit()

    archived = []
    real_prepare = ProductionFactsCapture.prepare_scoped_archive

    def spy_prepare(capture, *args, **kwargs):
        archived.append(args)
        return real_prepare(capture, *args, **kwargs)

    monkeypatch.setattr(ProductionFactsCapture, "prepare_scoped_archive", spy_prepare)
    previewed = service(case.conn).preview_create(intent)
    assert "plan_ref" in previewed["base"] and "tasks_complete" not in previewed
    loaded = read_draft(case.conn, draft_ref)
    assert loaded["draft_ref"] == draft_ref
    assert archived == []
    # 同一个观察点看得见归档：真的建一份草稿就归档一次。
    create(case, intent, key="trial-create-archive-02")
    assert len(archived) == 1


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
    """正式计划已换版本时，采用预检只点查方案头、库内草稿准入记下的基准版本和当前版本号就返回 trial_baseline_changed：
    不读方案快照（``scenario_snapshot_archive``）与整行草稿头、不解码准入、不核对准入存档，也不读草稿行、方案行、
    活表整表和执行台账。"""
    from core.services.workbench.facts import trial_policy
    from core.services.workbench.trial import adoption_validation
    from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
    from tests.workbench.trial_adoption_support import service as adoption_service

    case = trial_case
    # B1 的工序是 3 件 × 1 小时：各版正式计划都按真实的 3 小时排。
    case.plan(1, [case.op_id], end="2026-09-09T11:00:00")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="stale-version-trial-create")
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Saved on version 1"},
                                    draft["write_context"]["write_token"], "stale-version-trial-save-1")["data"]
    case.plan(2, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")

    def forbid(*args, **kwargs):
        raise AssertionError("A stale official version must be answered before reading rows, tables or the ledger")

    monkeypatch.setattr(WorkbenchTrialRepository, "scenario_snapshot_archive", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "draft_admission_header", forbid)
    monkeypatch.setattr(trial_policy, "validate_production_archive", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "draft_rows", forbid)
    monkeypatch.setattr(WorkbenchTrialRepository, "iter_scenario_rows", forbid)
    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", forbid)
    # 早门在受管现场读作用域里先答：打开作用域不读任何事实，过期的正式版本在读现场上下文（台账与随历史增长的表）之前即拒。
    monkeypatch.setattr(adoption_validation, "read_live_context", forbid)

    checked = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False
    assert [item["code"] for item in checked["validation"]["issues"]] == ["trial_baseline_changed"]
    assert [item["code"] for item in checked["write_context"]["blocked_reasons"]] == ["trial_baseline_changed"]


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

    real_new_ref = trial_service.new_ref

    def scenario_then_real_refs(scenario_ref):
        yield scenario_ref
        while True:
            yield real_new_ref()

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
        discard_res = client.post(
            f"{BASE}/drafts/{drafts[2]['draft_ref']}/discard",
            json={
                "request_key": "trial-catalog-discard-03",
                "write_token": drafts[2]["write_context"]["write_token"],
                "input": {"confirm": True},
            },
        )
        assert discard_res.status_code == 200, discard_res.get_json()
    finally:
        install_wall_clock(case.app, original_clock)

    assert saved_refs == ["b" * 48, "a" * 48]
    assert [
        row[0] for row in case.conn.execute("SELECT saved_at FROM WorkbenchTrialScenarios").fetchall()
    ] == ["2026-09-10T12:05:00", "2026-09-10T12:05:00"]
    expected_editing_draft_refs = [
        r[0]
        for r in case.conn.execute(
            "SELECT draft_ref FROM WorkbenchTrialDrafts WHERE status='editing' ORDER BY updated_at DESC, draft_ref ASC"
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
    assert expected_draft_refs == [drafts[2]["draft_ref"]] + expected_editing_draft_refs

    page1_res = client.get(BASE + "/drafts?page=1&size=2")
    page2_res = client.get(BASE + "/drafts?page=2&size=2")
    editing_only_res = client.get(BASE + "/drafts?status=editing&page=1&size=2")
    scen_page1_res = client.get(BASE + "/scenarios?page=1&size=1")
    scen_page2_res = client.get(BASE + "/scenarios?page=2&size=1")
    scen_by_base_res = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={plan_ref}&page=1&size=2")
    empty_page_res = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={'0' * 48}&page=1&size=2")

    assert all(
        res.status_code == 200
        for res in (page1_res, page2_res, editing_only_res, scen_page1_res, scen_page2_res, scen_by_base_res, empty_page_res)
    )
    page1_body = page1_res.get_json()
    page1 = page1_body["data"]
    page2 = page2_res.get_json()["data"]
    editing_only = editing_only_res.get_json()["data"]
    scen_page1 = scen_page1_res.get_json()["data"]
    scen_page2 = scen_page2_res.get_json()["data"]
    scen_by_base = scen_by_base_res.get_json()["data"]
    empty_page = empty_page_res.get_json()["data"]

    assert page1["page"] == {"number": 1, "size": 2, "total": 3, "pages": 2}
    assert page2["page"] == {"number": 2, "size": 2, "total": 3, "pages": 2}
    assert [item["draft_ref"] for item in page1["items"] + page2["items"]] == expected_draft_refs
    assert editing_only["page"] == {"number": 1, "size": 2, "total": 2, "pages": 1}
    assert [item["draft_ref"] for item in editing_only["items"]] == expected_editing_draft_refs
    assert all("scenario_ref" not in item for item in editing_only["items"])
    assert [item["scenario_count"] for item in editing_only["items"]] == [1, 1]
    assert [item["latest_saved_at"] for item in editing_only["items"]] == [
        "2026-09-10T12:05:00",
        "2026-09-10T12:05:00",
    ]
    assert scen_page1["page"] == {"number": 1, "size": 1, "total": 2, "pages": 2}
    assert scen_page2["page"] == {"number": 2, "size": 1, "total": 2, "pages": 2}
    assert [item["scenario_ref"] for item in scen_page1["items"] + scen_page2["items"]] == expected_scenario_refs
    assert scen_by_base["page"] == {"number": 1, "size": 2, "total": 2, "pages": 1}
    assert [item["scenario_ref"] for item in scen_by_base["items"]] == expected_scenario_refs
    assert empty_page["items"] == [] and empty_page["page"] == {"number": 1, "size": 2, "total": 0, "pages": 1}
    assert empty_page["state"] == "empty"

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


def _route_scope(collection, *, status="all", source=_ANY_SOURCE, draft_ref=None, page=1):
    """The scope the catalog route builds for these query arguments; omitted ones take the route's defaults."""
    return TrialCatalogScope(collection, status=status, page=page, size=20, draft_ref=draft_ref, **source)


_PAGES_IN_INDEX_ORDER = {
    "drafts": (_route_scope("drafts"), "idx_wb_trial_updated"),
    "drafts_next_page": (_route_scope("drafts", page=2), "idx_wb_trial_updated"),
    "drafts_by_status": (_route_scope("drafts", status="editing"), "idx_wb_trial_status"),
    "drafts_by_source": (_route_scope("drafts", source=_SOURCE), "idx_wb_trial_base"),
    "drafts_by_source_and_status": (_route_scope("drafts", status="editing", source=_SOURCE), "idx_wb_trial_base"),
    "scenarios": (_route_scope("scenarios"), "idx_wb_trial_scenario_saved"),
    "scenarios_next_page": (_route_scope("scenarios", page=2), "idx_wb_trial_scenario_saved"),
}


@pytest.mark.parametrize("name", sorted(_PAGES_IN_INDEX_ORDER))
def test_trial_catalog_page_reads_one_index_in_directory_order(schema_conn, name):
    scope, index = _PAGES_IN_INDEX_ORDER[name]
    (driving,) = _catalog_page_plan(schema_conn, scope)
    # 分页子查询只按与目录顺序同向的一条索引取当页，不做临时排序，展示关联都在当页之外。
    assert "USING INDEX " + index in driving and "TEMP B-TREE" not in driving, driving


def test_trial_scenarios_by_draft_use_the_draft_saved_index(schema_conn):
    inner = _catalog_page_plan(schema_conn, _route_scope("scenarios", draft_ref="b" * 48))
    # 方案按草稿筛选走 idx_wb_trial_scenario_draft(draft_ref, saved_at DESC)，允许同秒按 scenario_ref 兜底排序。
    assert "USING INDEX idx_wb_trial_scenario_draft (draft_ref=?)" in inner[0], inner


def test_trial_scenarios_by_source_find_their_drafts_through_the_source_index(schema_conn):
    inner = _catalog_page_plan(schema_conn, _route_scope("scenarios", source=_SOURCE))
    # 方案按来源：先按来源索引找到这一来源的草稿，再对这一小组方案按保存时间排序（排序列与筛选列分在两张表）。
    assert "USING INDEX idx_wb_trial_base (base_kind=? AND base_ref=?)" in inner[0], inner


def test_trial_update_triggers_skip_immutable_archive_columns_and_reject_baseline_mutation(trial_case):
    """公开改一行草稿时（推进试调记录修订），不可变基线触发器（BEFORE UPDATE OF）不触发，来源修订触发器也不读
    admission_json / original_json；拿另一份合法草稿（基于另一批的新正式计划）的真实准入与原始行去改不可变列被拒。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    draft = create(case, official(case), key="trial-trig-create-01")
    revision_sql = "SELECT revision FROM WorkbenchSourceRevisions WHERE source_key='trial_records'"
    rev_before = case.conn.execute(revision_sql).fetchone()[0]
    trigger_reads, fired_triggers = set(), set()

    def authorize(action, table, column, _database, trigger_name):
        if trigger_name:
            fired_triggers.add(trigger_name)
            if action == sqlite3.SQLITE_READ and table and column:
                trigger_reads.add((table, column))
        return sqlite3.SQLITE_OK

    case.conn.set_authorizer(authorize)
    try:
        assert change(case, draft, key="trial-trig-change-01")["ok"] is True
    finally:
        case.conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

    assert not ({"wb_trialdrafts_identity", "wb_trialrows_identity"} & fired_triggers), fired_triggers
    assert ("WorkbenchTrialDrafts", "admission_json") not in trigger_reads
    assert ("WorkbenchTrialRows", "original_json") not in trigger_reads
    assert case.conn.execute(revision_sql).fetchone()[0] > rev_before

    case.plan(2, [op2])
    other = create(case, {"base": {"plan_ref": case.plan_ref(2)}}, key="trial-trig-create-02")
    other_admission, other_original = case.conn.execute(
        "SELECT d.admission_json, r.original_json FROM WorkbenchTrialDrafts d "
        "JOIN WorkbenchTrialRows r ON r.draft_ref = d.draft_ref WHERE d.draft_ref = ?",
        (other["draft_ref"],),
    ).fetchone()
    with pytest.raises(sqlite3.IntegrityError, match="trial baseline is immutable"):
        case.conn.execute(
            "UPDATE WorkbenchTrialDrafts SET admission_json=?,revision=revision+1 WHERE draft_ref=?",
            (other_admission, draft["draft_ref"]),
        )
    with pytest.raises(sqlite3.IntegrityError, match="trial baseline is immutable"):
        case.conn.execute(
            "UPDATE WorkbenchTrialRows SET original_json=? WHERE draft_ref=?", (other_original, draft["draft_ref"])
        )
    case.conn.rollback()


def test_trial_read_scope_rejects_explicit_null_bounds_and_change_advances_draft_revision(trial_case):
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
    updated = changed(trial_case, draft, key="trial-returning-rev-0001")
    assert len(updated["change_history"]) == 1
    assert (
        trial_case.conn.execute(
            "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)
        ).fetchone()[0]
        == 2
    )


def test_scenario_rows_query_uses_ordinal_index_and_has_unique_scenario_ordinal_index(trial_case):
    """A20：方案行读取（整页读回与派生沿用两条）按 (scenario_ref, ordinal) 命中索引免临时排序，原安排按
    source_row_ref 联查草稿行主键；真实建稿并保存后截下仓储实际发出的语句核读取计划，再经
    pragma_index_list/pragma_index_info 核库表确有 UNIQUE(scenario_ref, ordinal) 这条唯一索引。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    d1 = create(case, official(case, ids=[case.op_id, op2]), key="a20-create-d1-0001")
    saved = service(case.conn).save(
        d1["draft_ref"], {"name": "A20 ordinal index"}, d1["write_context"]["write_token"], "a20-save-00000001"
    )["data"]

    repo = WorkbenchTrialRepository(case.conn)
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        assert len(list(repo.iter_scenario_rows(saved["scenario_ref"]))) == 2
        assert len(list(repo.iter_scenario_replay_rows(saved["scenario_ref"]))) == 2
    finally:
        case.conn.set_trace_callback(None)
    assert statements, statements
    for sql in statements:
        plan = [str(row[-1]).upper() for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
        assert all(detail.startswith("SEARCH") and "INDEX" in detail for detail in plan), plan
        assert any("WORKBENCHTRIALSCENARIOROWS" in detail and "SCENARIO_REF=?" in detail for detail in plan), plan
        assert any("WORKBENCHTRIALROWS" in detail and "ROW_REF=?" in detail for detail in plan), plan
        assert not any("TEMP B-TREE" in detail for detail in plan), plan

    unique_keys = [
        tuple(info[0] for info in case.conn.execute(
            "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index["name"],)))
        for index in case.conn.execute("SELECT name, \"unique\", origin FROM pragma_index_list(?)",
                                       ("WorkbenchTrialScenarioRows",)).fetchall()
        if index["unique"] == 1 and index["origin"] == "u"
    ]
    assert ("scenario_ref", "ordinal") in unique_keys, unique_keys


def test_draft_baseline_freshness_orthogonal_to_validation_and_excluded_from_saved_scenario(trial_case):
    """正式计划升版后，活草稿的 validation 仅表达排程约束（0 冲突时保持 valid），新鲜度由顶层 baseline_freshness 独立表达；
    已保存方案的回读不包含实时 baseline_freshness，采用门禁仍以 trial_baseline_changed 拦截。"""
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
    from tests.workbench.trial_adoption_support import service as adoption_service
    from tests.workbench.trial_support import NOW
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = trial_case
    # 双侧均无正式计划 (None, None) 时建基于候选的草稿，baseline_freshness.current 为 True。
    accepted = case.accept(key="ortho-fresh-run-01", settings=case.settings("B1"))
    run_res = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    cand_ref = run_res["candidates"][0]["candidate_ref"]
    cand_draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="ortho-fresh-cand-01")
    assert cand_draft["baseline_freshness"] == {
        "current": True,
        "baseline": {"plan_ref": None, "version": None},
        "current_official": {"plan_ref": None, "version": None},
        "message": None,
    }

    draft = create(case, official(case), key="ortho-fresh-create-01")
    v1_ref = case.plan_ref(1)
    assert draft["validation"] == {"constraints_status": "valid", "issues": []}
    assert draft["baseline_freshness"] == {
        "current": True,
        "baseline": {"plan_ref": v1_ref, "version": 1},
        "current_official": {"plan_ref": v1_ref, "version": 1},
        "message": None,
    }

    # 正式计划升至 v2 后重读旧草稿：无排程冲突时 validation 仍为 valid，baseline_freshness 标记过期。
    case.plan(2, [case.op_id])
    v2_ref = case.plan_ref(2)
    stale = read_draft(case.conn, draft["draft_ref"])
    assert stale["validation"] == {"constraints_status": "valid", "issues": []}
    assert stale["baseline_freshness"] == {
        "current": False,
        "baseline": {"plan_ref": v1_ref, "version": 1},
        "current_official": {"plan_ref": v2_ref, "version": 2},
        "message": "建草稿时的正式计划已经变了，草稿没有自动切到最新计划。",
    }

    # 普通保存后重开的方案不带实时 baseline_freshness。
    saved = written_scenario(service(case.conn), service(case.conn).save(
        stale["draft_ref"],
        {"name": "Stale baseline comparison"},
        stale["write_context"]["write_token"],
        "ortho-fresh-save-01",
    ))
    assert "baseline_freshness" not in saved
    assert saved["validation"] == {"constraints_status": "valid", "issues": []}

    # 采用预检（草稿一步采用与方案采用）仍产出 trial_baseline_changed 拦截过期直采。
    sa_service = WorkbenchTrialSaveAndAdoptService(
        case.conn,
        integration_enabled=True,
        context_factory=lambda ref, actions, snap: issue_write_context(case.conn, ref, actions, snap, clock=lambda: NOW),
        context_admitter=lambda token, ref, action: admit_write_context(case.conn, token, ref, action, clock=lambda: NOW),
        clock=lambda: NOW,
    )
    sa_prev = sa_service.preview_save_and_adopt(stale["draft_ref"], expected_revision=stale["revision"])
    assert sa_prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in sa_prev["validation"]["issues"]] == ["trial_baseline_changed"]

    sc_prev = adoption_service(case.conn).preview(saved["scenario_ref"])
    assert sc_prev["validation"]["can_adopt"] is False
    assert [row["code"] for row in sc_prev["validation"]["issues"]] == ["trial_baseline_changed"]

    # 放弃草稿终态命令也不带 baseline_freshness。
    discarded = service(case.conn).discard(
        stale["draft_ref"], {"confirm": True}, stale["write_context"]["write_token"], "ortho-fresh-discard-01"
    )["data"]
    assert "baseline_freshness" not in discarded
    assert discarded["validation"] == {"constraints_status": "valid", "issues": []}


def test_trial_draft_name_cascade_count_and_external_supplier_projection(trial_case):
    """Pillar 5: v53 WorkbenchTrialDrafts.name 全链路（不进写票快照、refresh 继承、目录标题）、顺延计数与外协供应商投影。"""
    from core.services.workbench.trial.catalog import WorkbenchTrialCatalogService
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.identity_metadata_support import insert_row

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('EXT', '热处理', 'external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id, name) VALUES ('SUP-A', '华东外协厂')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('SUP-A', 'EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        {
            "group_id": "EG-1", "part_no": "P1", "start_seq": 3, "end_seq": 3,
            "merge_mode": "merged", "total_us": 2 * DAY_US, "supplier_id": "SUP-A",
        },
    )
    insert_row(
        case.conn,
        "PartOperations",
        {
            "part_no": "P1", "seq": 3, "op_type_id": "EXT", "op_type_name": "热处理",
            "source": "external", "supplier_id": "SUP-A", "ext_group_id": "EG-1", "ext_us": 2 * DAY_US,
            "setup_us": None, "unit_us": None, "status": "active",
        },
    )
    op2 = case.operation("B1", seq=2, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    op_ext = case.operation(
        "B1", seq=3, op_type_id="EXT", op_type_name="热处理", source="external",
        machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US, supplier_id="SUP-A",
    )
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
            {"op_id": op2, "machine_id": "M1", "operator_id": "O1", "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op_ext, "machine_id": None, "operator_id": None, "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-11T11:00:00"},
        ],
    )
    case.conn.commit()
    base = {"plan_ref": case.plan_ref(1)}

    # 1. 自动预检仅传 {base, scope}，用户随后补填草稿名称提交 create 不触发 409 snapshot_stale
    svc = service(case.conn)
    previewed = svc.preview_create({"base": base, "scope": {}})
    created = written_draft(svc, svc.create(
        {"base": base, "scope": {}, "name": "  急件插单试调  "},
        previewed["write_context"]["write_token"],
        "pillar5-draft-name-create-01",
    ))
    assert created["name"] == "急件插单试调"
    saved = svc.save(
        created["draft_ref"],
        {"name": created["name"]},
        created["write_context"]["write_token"],
        "pillar5-draft-name-save-01",
    )["data"]
    assert set(load_object(case.conn.execute(
        "SELECT resources_json FROM WorkbenchTrialScenarios WHERE scenario_ref=?", (saved["scenario_ref"],)
    ).fetchone()[0]).keys()) == {"machines", "operators", "authorizations", "op_types"}

    # 2. 外协工序投影携带供应商名与外协组信息，且不扩充 saved_resources 4 键
    ext_task = next(t for t in created["tasks"] if t["source"] == "external")
    assert ext_task["supplier_label"] == "华东外协厂"
    assert ext_task["supplier_ref"] is not None
    assert ext_task["external_group"] is not None
    assert ext_task["external_group"]["total_days"] == 2.0

    # 3. 目录展示自定义草稿名，且 refresh 继承原草稿名称
    page, _ = WorkbenchTrialCatalogService(case.conn).catalog(
        TrialCatalogScope("drafts", status="all", page=1, size=20, base_kind=None, base_ref=None, draft_ref=None),
        bind_snapshot=lambda _s, _c: "snap",
    )
    row = next(item for item in page["items"] if item["draft_ref"] == created["draft_ref"])
    assert row["name"] == "急件插单试调"
    assert row["display_name"] == "急件插单试调"

    ref_prev = svc.preview_refresh(created["draft_ref"])
    refreshed = written_draft(svc, svc.refresh(
        created["draft_ref"], {}, ref_prev["write_context"]["write_token"], "pillar5-draft-name-refresh-01"
    ))
    assert refreshed["name"] == "急件插单试调"

    # 4. 单道调整回执包含 cascaded_successor_count（不顺延为 0，顺延后道 >= 1）
    first_task = next(t for t in created["tasks"] if t["sequence"] == 1)
    no_casc = svc.change(
        created["draft_ref"],
        {
            "task_ref": first_task["task_ref"],
            "machine_ref": first_task["machine_ref"],
            "operator_ref": first_task["operator_ref"],
            "start": "2026-09-09T09:00:00",
            "cascade_downstream": False,
        },
        created["write_context"]["write_token"],
        "pillar5-cascade-count-0",
    )["data"]
    assert no_casc["cascaded_successor_count"] == 0

    with_casc = svc.change(
        created["draft_ref"],
        {
            "task_ref": first_task["task_ref"],
            "machine_ref": first_task["machine_ref"],
            "operator_ref": first_task["operator_ref"],
            "start": "2026-09-09T11:00:00",
            "cascade_downstream": True,
        },
        read_draft(case.conn, created["draft_ref"])["write_context"]["write_token"],
        "pillar5-cascade-count-pos",
    )["data"]
    assert with_casc["cascaded_successor_count"] >= 1

    # 5. 非法草稿名（含 NUL 或超 120 字）被 400 拒绝
    with pytest.raises(WorkbenchCommandRejected) as bad_nul:
        svc.preview_create({"base": base, "scope": {}, "name": "bad\x00name"})
    assert bad_nul.value.status == 400
    with pytest.raises(WorkbenchCommandRejected) as bad_len:
        svc.preview_create({"base": base, "scope": {}, "name": "x" * 121})
    assert bad_len.value.status == 400
