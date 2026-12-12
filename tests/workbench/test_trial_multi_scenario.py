"""T0/T1: one draft saving multiple independent scenarios, deduplicated catalog, and stable adoption history ticket."""

import sqlite3
from datetime import datetime

import pytest
from flask import Blueprint

from core.models.enums import TRIAL_BASE_KIND_VALUES, TRIAL_DRAFT_STATUS_VALUES, TrialBaseKind
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
from core.services.workbench.trial.adoption_validation import validate_trial_adoption
from tests.workbench.trial_support import BASE, api, changed, create, official, read_draft, read_scenario, service
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.trial_adoption import register_trial_adoption_routes
from web.routes.workbench.trial_adoption_history import register_trial_adoption_history_routes
from web.runtime_host import install_wall_clock


def _save(conn, draft, name, key):
    return service(conn).save(draft["draft_ref"], {"name": name}, draft["write_context"]["write_token"], key)


def test_trial_enums_expose_trial_scenario_base_and_drop_saved_draft_status():
    assert TrialBaseKind.TRIAL_SCENARIO.value == "trial_scenario"
    assert TRIAL_BASE_KIND_VALUES == ("plan_ref", "candidate_ref", "trial_scenario")
    assert TRIAL_DRAFT_STATUS_VALUES == ("editing", "discarded")


def test_one_draft_saves_independent_scenarios_and_keeps_editing_and_adoption_ticket(trial_case):
    """同一草稿保存甲 -> 改工序 -> 保存乙：草稿仍为 editing 且修订不变；甲、乙各自保留保存时的安排且采用读回不受后续编辑影响；
    草稿继续改动不让甲的采用历史读票失效；最后放弃草稿后草稿行触发器仍阻止修改。"""
    case = trial_case
    case.app.config["SECRET_KEY"] = "multi-scenario-adoption-history-secret"
    draft = create(case, official(case), key="multi-scenario-create-01")
    draft_ref = draft["draft_ref"]
    rev_initial = case.conn.execute(
        "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft_ref,)
    ).fetchone()[0]
    assert rev_initial == 1

    # 1. 保存方案甲（原安排：M1/O1 08:00-11:00）
    saved_a = _save(case.conn, draft, "方案甲", "multi-scenario-save-a01")["data"]
    saved_a_view = read_scenario(case.conn, saved_a["scenario_ref"])
    after_a = read_draft(case.conn, draft_ref)
    assert after_a["status"] == "editing"
    assert after_a["write_context"]["write_token"] is not None
    rev_after_a = case.conn.execute(
        "SELECT revision FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft_ref,)
    ).fetchone()[0]
    assert rev_after_a == rev_initial

    # 2. 注册采用历史路由并获取方案甲的采用历史读票
    client = api(case)
    adopt_bp = Blueprint("multi_trial_adoption", __name__)
    register_trial_adoption_routes(adopt_bp)
    case.app.register_blueprint(adopt_bp)
    hist_bp = Blueprint("multi_trial_adoption_history", __name__)
    register_trial_adoption_history_routes(hist_bp)
    case.app.register_blueprint(hist_bp)

    hist_a_before = client.get(f"/api/workbench/v1/trial/scenarios/{saved_a['scenario_ref']}/adoption-history")
    assert hist_a_before.status_code == 200, hist_a_before.get_json()
    hist_a_snap = hist_a_before.get_json()["meta"]["snapshot_ref"]

    # 3. 草稿继续改工序到 M2/O2 13:00-16:00，并保存方案乙
    edited = changed(
        case,
        after_a,
        start="2026-09-09T13:00:00",
        machine="M2",
        operator="O2",
        key="multi-scenario-change-01",
    )
    assert edited["tasks"][0]["start"] == "2026-09-09T13:00:00"
    assert edited["tasks"][0]["machine_ref"] == case.ref("machine", "M2")
    saved_b = _save(case.conn, edited, "方案乙", "multi-scenario-save-b01")["data"]
    assert saved_b["scenario_ref"] != saved_a["scenario_ref"]

    # 4. 方案甲、乙详情与采用核对各自保持保存当时的安排，不受草稿后续改动影响
    reopened_a = read_scenario(case.conn, saved_a["scenario_ref"])
    reopened_b = read_scenario(case.conn, saved_b["scenario_ref"])
    assert reopened_a == saved_a_view
    assert reopened_a["tasks"][0]["start"] == "2026-09-09T08:00:00"
    assert reopened_a["tasks"][0]["machine_ref"] == case.ref("machine", "M1")
    assert reopened_b["tasks"][0]["start"] == "2026-09-09T13:00:00"
    assert reopened_b["tasks"][0]["machine_ref"] == case.ref("machine", "M2")

    verified_a = load_verified_scenario(case.conn, saved_a["scenario_ref"])
    assert verified_a.rows[0]["current"]["start"] == "2026-09-09T08:00:00"
    assert verified_a.rows[0]["current"]["machine_id"] == "M1"
    evidence_a = validate_trial_adoption(case.conn, saved_a["scenario_ref"], evaluated_at=datetime(2026, 9, 10, 12))
    assert evidence_a.outcome.validated_payload.schedule_rows[0].machine_id == "M1"
    assert evidence_a.outcome.validated_payload.schedule_rows[0].start_time == datetime(2026, 9, 9, 8, 0)

    # 5. 草稿修订已推进后，方案甲的采用历史读票依然有效
    hist_a_after = client.get(
        f"/api/workbench/v1/trial/scenarios/{saved_a['scenario_ref']}/adoption-history",
        query_string={"snapshot_ref": hist_a_snap},
    )
    assert hist_a_after.status_code == 200, hist_a_after.get_json()
    assert hist_a_after.get_json()["meta"]["snapshot_ref"] == hist_a_snap

    # 6. 放弃草稿：状态变为 discarded、提示只说已放弃、且触发器阻止再改草稿行
    latest_draft = read_draft(case.conn, draft_ref)
    discarded = service(case.conn).discard(
        draft_ref, {"confirm": True}, latest_draft["write_context"]["write_token"], "multi-scenario-discard-01"
    )
    assert discarded["data"]["status"] == "discarded"
    closed_draft = read_draft(case.conn, draft_ref)
    assert closed_draft["status"] == "discarded"
    assert closed_draft["write_context"]["write_token"] is None
    blocked_msg = closed_draft["write_context"]["blocked_reasons"][0]["message"]
    assert "放弃" in blocked_msg and "已保存" not in blocked_msg
    # 放弃后向草稿的具体行写回方案甲保存的真实安排，同样被拦下。
    row_ref, saved_current = case.conn.execute(
        "SELECT source_row_ref, current_json FROM WorkbenchTrialScenarioRows WHERE scenario_ref=? ORDER BY ordinal LIMIT 1",
        (saved_a["scenario_ref"],),
    ).fetchone()
    with pytest.raises(sqlite3.IntegrityError, match="closed trial is immutable"):
        case.conn.execute("UPDATE WorkbenchTrialRows SET current_json=? WHERE row_ref=?", (saved_current, row_ref))


def test_save_idempotency_conflict_and_duplicate_name_with_new_key(trial_case):
    """同请求键重放返回同一方案；同请求键改名报 request_key_conflict；新请求键同名生成第二份方案。"""
    case = trial_case
    draft = create(case, official(case), key="dup-scenario-create-001")
    token = draft["write_context"]["write_token"]

    first = service(case.conn).save(draft["draft_ref"], {"name": "同名方案"}, token, "dup-scenario-save-key-01")
    replayed = service(case.conn).save(draft["draft_ref"], {"name": "同名方案"}, token, "dup-scenario-save-key-01")
    assert replayed["replayed"] is True
    assert replayed["data"]["scenario_ref"] == first["data"]["scenario_ref"]

    with pytest.raises(WorkbenchCommandRejected) as conflict:
        service(case.conn).save(draft["draft_ref"], {"name": "改名冲突"}, token, "dup-scenario-save-key-01")
    assert conflict.value.code == "request_key_conflict"

    second = service(case.conn).save(draft["draft_ref"], {"name": "同名方案"}, token, "dup-scenario-save-key-02")
    assert second["replayed"] is False
    assert second["data"]["scenario_ref"] != first["data"]["scenario_ref"]
    assert second["data"]["name"] == "同名方案"


def test_catalog_deduplicates_drafts_filters_scenarios_by_draft_and_labels_trial_scenario_base(trial_case):
    """一稿三案时草稿页仅占一行且带 scenario_count/latest_saved_at；方案页支持按 draft_ref 筛选且与来源筛选互斥；
    drafts?status=saved 拒收 400；trial_scenario 来源显示“基于试调方案《名》”。"""
    case = trial_case
    intent = official(case)
    plan_ref = intent["base"]["plan_ref"]
    draft = create(case, intent, key="catalog-multi-create-01")
    draft_ref = draft["draft_ref"]
    client = api(case)

    times = [
        datetime(2026, 9, 10, 12, 1, 0),
        datetime(2026, 9, 10, 12, 2, 0),
        datetime(2026, 9, 10, 12, 3, 0),
    ]
    saved_refs = []
    for idx, moment in enumerate(times, 1):
        install_wall_clock(case.app, lambda m=moment: m)
        res = client.post(
            f"{BASE}/drafts/{draft_ref}/save",
            json={
                "request_key": f"catalog-multi-save-00{idx}",
                "write_token": draft["write_context"]["write_token"],
                "input": {"name": f"方案{idx}"},
            },
        )
        assert res.status_code == 200, res.get_json()
        saved_refs.append(res.get_json()["data"]["scenario_ref"])

    # 草稿页：一稿三案只占 1 行，标题固定“来源 + 的试调”，无 scenario_ref，含 scenario_count=3 与 latest_saved_at
    drafts_res = client.get(f"{BASE}/drafts?page=1&size=20")
    assert drafts_res.status_code == 200, drafts_res.get_json()
    drafts_data = drafts_res.get_json()["data"]
    assert drafts_data["page"]["total"] == 1
    assert len(drafts_data["items"]) == 1
    item = drafts_data["items"][0]
    assert item["draft_ref"] == draft_ref
    assert item["display_name"] == "正式计划 v1的试调"
    assert item["status"] == "editing"
    assert "scenario_ref" not in item
    assert item["scenario_count"] == 3
    assert item["latest_saved_at"] == "2026-09-10T12:03:00"

    # 草稿页拒绝已移除的 status=saved
    bad_status = client.get(f"{BASE}/drafts?status=saved")
    assert bad_status.status_code == 400
    assert bad_status.get_json()["error"]["code"] == "invalid_input"

    # 方案页按 draft_ref 筛选：返回全部 3 份，按 saved_at DESC 排序
    by_draft = client.get(f"{BASE}/scenarios?draft_ref={draft_ref}&page=1&size=20")
    assert by_draft.status_code == 200, by_draft.get_json()
    by_draft_data = by_draft.get_json()["data"]
    assert by_draft_data["page"]["total"] == 3
    assert [row["scenario_ref"] for row in by_draft_data["items"]] == list(reversed(saved_refs))
    assert all(row["status"] == "saved" for row in by_draft_data["items"])

    # 方案页按来源筛选照旧返回 3 份
    by_base = client.get(f"{BASE}/scenarios?base_kind=plan_ref&base_ref={plan_ref}&page=1&size=20")
    assert by_base.status_code == 200, by_base.get_json()
    assert by_base.get_json()["data"]["page"]["total"] == 3

    # 方案页同时传 draft_ref 与 base_kind/base_ref 返回 400
    conflict_filter = client.get(
        f"{BASE}/scenarios?draft_ref={draft_ref}&base_kind=plan_ref&base_ref={plan_ref}"
    )
    assert conflict_filter.status_code == 400
    assert conflict_filter.get_json()["error"]["code"] == "invalid_input"

    # A06 真实路径回归：从真实已存方案派生新草稿（尚未保存子方案），目录返回公开 base={"scenario_ref": ...} 且可直接传回建稿预检。
    derived_draft = create(case, scenario_ref=saved_refs[0], key="cat-derived-create-01")
    derived_list = client.get(f"{BASE}/drafts?base_kind=trial_scenario&base_ref={saved_refs[0]}")
    assert derived_list.status_code == 200, derived_list.get_json()
    derived_item = derived_list.get_json()["data"]["items"][0]
    assert derived_item["draft_ref"] == derived_draft["draft_ref"]
    assert derived_item["base"] == {"scenario_ref": saved_refs[0]}
    assert "trial_scenario" not in derived_item["base"]
    assert derived_item["base_display_name"] == "基于试调方案《方案1》"
    assert derived_item["display_name"] == "基于试调方案《方案1》的试调"
    assert derived_item["scenario_count"] == 0
    assert derived_item["latest_saved_at"] is None
    derived_preview = client.post(f"{BASE}/drafts/preview", json={"base": derived_item["base"]})
    assert derived_preview.status_code == 200, derived_preview.get_json()
    assert derived_preview.get_json()["data"]["base"] == {"scenario_ref": saved_refs[0]}


def test_scenario_name_120_net_chars_consistent_across_save_and_save_and_adopt(trial_case):
    """A09：普通保存与一键保存并采用统一按 120 净字符准入（首尾空格裁剪后 120 字通过，121 字分别报 400 / 422）。"""
    case = trial_case
    case.app.config["WORKBENCH_CANDIDATE_ADOPTION_ENABLED"] = True
    draft = create(case, official(case), key="name-limit-create-01")
    draft_ref = draft["draft_ref"]
    client = api(case)
    adopt_bp = Blueprint("name_limit_trial_adoption", __name__)
    register_trial_adoption_routes(adopt_bp)
    case.app.register_blueprint(adopt_bp)

    valid_net = "甲" * 120
    padded_name = "  " + valid_net + "  "
    too_long = "甲" * 121

    # 普通 save：121 字拒收 400 invalid_input，首尾带空格的 120 净字准入并存为净值。
    save_bad = client.post(
        f"{BASE}/drafts/{draft_ref}/save",
        json={
            "request_key": "name-limit-save-bad-01",
            "write_token": draft["write_context"]["write_token"],
            "input": {"name": too_long},
        },
    )
    assert save_bad.status_code == 400, save_bad.get_json()
    assert save_bad.get_json()["error"]["code"] == "invalid_input"

    save_ok = client.post(
        f"{BASE}/drafts/{draft_ref}/save",
        json={
            "request_key": "name-limit-save-ok-01",
            "write_token": draft["write_context"]["write_token"],
            "input": {"name": padded_name},
        },
    )
    assert save_ok.status_code == 200, save_ok.get_json()
    saved_data = save_ok.get_json()["data"]
    assert saved_data["name"] == valid_net
    assert read_scenario(case.conn, saved_data["scenario_ref"])["name"] == valid_net

    # 一键保存并采用：121 字拒收 422 且定位 fields=['name']，首尾带空格的 120 净字准入并存为净值。
    sa_prev = client.post(
        f"{BASE}/drafts/{draft_ref}/save-and-adopt-preview",
        json={"expected_revision": draft["revision"]},
    )
    assert sa_prev.status_code == 200, sa_prev.get_json()
    sa_token = sa_prev.get_json()["data"]["write_context"]["write_token"]

    sa_bad = client.post(
        f"{BASE}/drafts/{draft_ref}/save-and-adopt",
        json={
            "request_key": "name-limit-sa-bad-01",
            "write_token": sa_token,
            "input": {"name": too_long, "declared_operator": "计划员"},
        },
    )
    assert sa_bad.status_code == 422, sa_bad.get_json()
    sa_bad_err = sa_bad.get_json()["error"]
    assert [item["path"] for item in sa_bad_err["fields"]] == ["name"]

    sa_ok = client.post(
        f"{BASE}/drafts/{draft_ref}/save-and-adopt",
        json={
            "request_key": "name-limit-sa-ok-01",
            "write_token": sa_token,
            "input": {"name": padded_name, "declared_operator": "计划员"},
        },
    )
    assert sa_ok.status_code == 200, sa_ok.get_json()
    sa_data = sa_ok.get_json()["data"]
    assert sa_data["scenario_name"] == valid_net
    assert read_scenario(case.conn, sa_data["scenario_ref"])["name"] == valid_net


def test_workbench_trial_drafts_name_column_default_check_and_immutability_trigger(trial_case):
    """契约 3：WorkbenchTrialDrafts.name 默认空串、受长度<=120与禁 NUL CHECK 约束，并纳入基线不可变触发器。"""
    case = trial_case
    draft = create(case, official(case), key="draft-name-contract-01")
    draft_ref = draft["draft_ref"]
    row = case.conn.execute(
        "SELECT name, base_kind, base_ref, admission_json, row_count, validation_json, created_at, updated_at, local_operator "
        "FROM WorkbenchTrialDrafts WHERE draft_ref=?",
        (draft_ref,),
    ).fetchone()
    assert row["name"] == ""

    with pytest.raises(sqlite3.IntegrityError, match="trial baseline is immutable"):
        case.conn.execute(
            "UPDATE WorkbenchTrialDrafts SET name = '改名草稿', revision = revision + 1 WHERE draft_ref = ?",
            (draft_ref,),
        )
    case.conn.rollback()

    for idx, bad_name in enumerate(("超" * 121, "含空字节\x00名"), 1):
        new_ref = f"{idx:048x}"
        req_key = f"draft-name-bad-check-{idx:02d}"
        with pytest.raises(sqlite3.IntegrityError):
            case.conn.execute(
                """INSERT INTO WorkbenchTrialDrafts (
                    draft_ref, name, base_kind, base_ref, admission_json, row_count,
                    revision, status, validation_json, created_at, updated_at, local_operator, request_key
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 'editing', ?, ?, ?, ?, ?)""",
                (
                    new_ref,
                    bad_name,
                    row["base_kind"],
                    row["base_ref"],
                    row["admission_json"],
                    row["row_count"],
                    row["validation_json"],
                    row["created_at"],
                    row["updated_at"],
                    row["local_operator"],
                    req_key,
                ),
            )
        case.conn.rollback()
