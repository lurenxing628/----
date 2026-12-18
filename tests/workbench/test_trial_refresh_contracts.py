"""按现场刷新、建稿两阶段写票与建稿/刷新预检问题标签的回归（自 ``test_trial_derive_refresh`` 拆出）。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts import trial_policy
from core.services.workbench.trial import service as trial_service
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.trial_adoption_support import op_ref
from tests.workbench.trial_support import (
    BASE,
    NOW,
    api,
    batch_command,
    candidate,
    create,
    move,
    official,
    read_draft,
    read_scenario,
    report_internal,
    run_and_adopt,
    save_scenario,
    service,
    task_by_op,
    whole_column_reads,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web import public_token_registry
from web.runtime_host import install_wall_clock, wall_clock


def _forbid(name):
    def _boom(*_args, **_kwargs):
        raise AssertionError(f"{name} must not be called")
    return _boom


def test_refresh_against_new_official_plan_and_rejections(trial_case, monkeypatch):
    """T4 测试 4 + A11/A14/A15：无正式计划 409 no_official_plan 且 0 次读草稿准入；候选根（含候选根派生草稿）只定点读出
    来源身份就报 refresh_candidate_root，不读草稿行、不解码整份准入；正式计划根与派生草稿经 HTTP 刷新，旧票改动后
    confirm_head 直接 409 stale_write 且 0 次 load_refresh_base；固定时钟下 GET meta['as_of'] 与草稿内部
    evaluated_at 严格一致。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    client = api(case)

    cand_draft = create(case, candidate(case), key="refresh-t4-cand-d1")
    with monkeypatch.context() as mp:
        mp.setattr(WorkbenchTrialRepository, "draft_refresh_scalars", _forbid("draft_refresh_scalars"))
        no_plan_res = client.post(f"{BASE}/drafts/{cand_draft['draft_ref']}/refresh-preview", json={})
    assert no_plan_res.status_code == 409 and no_plan_res.get_json()["error"]["code"] == "no_official_plan"
    assert "还没有正式计划，不能按现场刷新" in no_plan_res.get_json()["error"]["message"]

    _, v1 = run_and_adopt(case, "t4-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    cand_root_res = client.post(f"{BASE}/drafts/{cand_draft['draft_ref']}/refresh-preview", json={})
    assert cand_root_res.status_code == 409 and cand_root_res.get_json()["error"]["code"] == "refresh_candidate_root"
    assert "这份试调来自排产候选，请重新排产后再试调" in cand_root_res.get_json()["error"]["message"]
    # R2-A13 + R10：候选根派生草稿（base_kind == "trial_scenario"）在 read_refresh_draft_spec 定点读出来源身份后即报 409，
    # 0 次读草稿行、0 次读整份准入
    cand_saved = save_scenario(case.conn, read_draft(case.conn, cand_draft["draft_ref"]), "候选派生来源", "refresh-t4-cand-s1")
    cand_derived = create(case, scenario_ref=cand_saved["scenario_ref"], key="refresh-t4-cand-d2")
    hdr = WorkbenchTrialRepository(case.conn).draft_scalar_header(cand_derived["draft_ref"])
    assert hdr is not None and hdr["base_kind"] == "trial_scenario"
    with monkeypatch.context() as mp:
        mp.setattr(WorkbenchTrialRepository, "iter_draft_replay_rows", _forbid("iter_draft_replay_rows"))
        mp.setattr(WorkbenchTrialRepository, "draft_admission_header", _forbid("draft_admission_header"))
        mp.setattr(trial_policy, "admit_draft_header", _forbid("admit_draft_header"))
        der_prev_409 = client.post(f"{BASE}/drafts/{cand_derived['draft_ref']}/refresh-preview", json={})
    assert der_prev_409.status_code == 409 and der_prev_409.get_json()["error"]["code"] == "refresh_candidate_root"
    # R2-A13：建稿写票受理时有效、在锁外读与核对期间过期：写锁内 confirm_live 就 409 stale_write，不写草稿也不写回执
    svc, create_intent = service(case.conn), {"base": {"plan_ref": v1["plan_ref"]}}
    exp_tok = svc.preview_create(create_intent)["write_context"]["write_token"]
    drafts_before = case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialDrafts").fetchone()[0]
    t0 = time.time()
    with monkeypatch.context() as mp:
        mp.setattr(public_token_registry, "time", SimpleNamespace(time=iter((t0, t0 + 3600)).__next__))
        with pytest.raises(WorkbenchCommandRejected) as exp_err:
            svc.create(create_intent, exp_tok, "create-expired-short-01")
    assert (exp_err.value.code, exp_err.value.status) == ("stale_write", 409)
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialDrafts").fetchone()[0] == drafts_before
    assert case.conn.execute(
        "SELECT COUNT(*) FROM WorkbenchCommandReceipts WHERE request_key=?", ("create-expired-short-01",)
    ).fetchone()[0] == 0

    op1_ref = op_ref(case.conn, case.op_id)
    v1_draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="refresh-t4-v1-d1")
    v1_draft = move(case, v1_draft, op1_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="refresh-t4-chg-01")
    case.batch("B3")
    case.operation("B3", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v2 = run_and_adopt(case, "t4-v2", "B1", "B2", "B3", start_date="2026-09-10", evaluated_at=NOW)

    preview_res = client.post(f"{BASE}/drafts/{v1_draft['draft_ref']}/refresh-preview", json={})
    assert preview_res.status_code == 200, preview_res.get_json()
    preview_data = preview_res.get_json()["data"]
    assert preview_data["draft_ref"] == v1_draft["draft_ref"]
    assert preview_data["base"] == {"plan_ref": v2["plan_ref"]}
    assert preview_data["baseline"] == {"plan_ref": v2["plan_ref"], "version": v2["version"]}
    assert preview_data["derivation"] == {
        "kind": "refresh", "from": v1_draft["draft_ref"],
        "from_name": f"正式计划 v{v1['version']}的试调", "carried": 1, "skipped": [],
    }
    token = preview_data["write_context"]["write_token"]
    batch_command(case, "B3", remark="仅改备注不令刷新写票失效")
    refresh_res = client.post(
        f"{BASE}/drafts/{v1_draft['draft_ref']}/refresh",
        json={"request_key": "refresh-t4-exec-01", "write_token": token, "input": {}},
    )
    assert refresh_res.status_code == 200, refresh_res.get_json()
    receipt = refresh_res.get_json()["data"]
    assert set(receipt) == {"draft_ref", "revision", "status"}, receipt
    refreshed_res = client.get(f"{BASE}/drafts/{receipt['draft_ref']}")
    assert refreshed_res.status_code == 200, refreshed_res.get_json()
    refreshed = refreshed_res.get_json()["data"]
    assert refreshed["draft_ref"] != v1_draft["draft_ref"] and refreshed["base"] == {"plan_ref": v2["plan_ref"]}
    assert refreshed["baseline"] == {"plan_ref": v2["plan_ref"], "version": v2["version"]}
    assert refreshed["task_count"] == 3 and refreshed["change_history"] == [] and refreshed["derivation"] == preview_data["derivation"]
    assert task_by_op(refreshed, op1_ref)["machine_ref"] == case.ref("machine", "M3")
    assert task_by_op(refreshed, op1_ref)["start"] == "2026-09-10T13:00:00"
    replayed_res = client.post(
        f"{BASE}/drafts/{v1_draft['draft_ref']}/refresh",
        json={"request_key": "refresh-t4-exec-01", "write_token": token, "input": {}},
    )
    assert replayed_res.status_code == 200 and replayed_res.get_json()["replayed"] is True
    assert replayed_res.get_json()["data"] == receipt

    old_after = read_draft(case.conn, v1_draft["draft_ref"])
    assert old_after["status"] == "editing"
    old_edited = move(case, old_after, op1_ref, machine="M1", operator="O1", start="2026-09-10T14:00:00", key="refresh-t4-old-edit-01")
    # A14：持旧 refresh-preview 票在草稿变更后提交 refresh，confirm_head 直接 409 stale_write，0 次调用 load_refresh_base
    with monkeypatch.context() as mp:
        mp.setattr(trial_service, "load_refresh_base", _forbid("load_refresh_base"))
        stale_res = client.post(
            f"{BASE}/drafts/{v1_draft['draft_ref']}/refresh",
            json={"request_key": "refresh-t4-exec-02", "write_token": token, "input": {}},
        )
    assert stale_res.status_code == 409 and stale_res.get_json()["error"]["code"] == "stale_write"

    # A11：固定/递增时钟下 GET draft 返回的 meta["as_of"] 与草稿内部 evaluated_at 严格一致（单次取钟）
    ticks = iter((datetime(2026, 9, 10, 12, 34, 56, 789000), datetime(2026, 9, 10, 12, 34, 56) + timedelta(seconds=30)))
    seen_eval, orig_live, orig_clock = [], trial_service.load_live_draft, wall_clock(case.app)

    def spy_live(*args, **kwargs):
        seen_eval.append(kwargs["evaluated_at"])
        return orig_live(*args, **kwargs)

    install_wall_clock(case.app, ticks.__next__)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(trial_service, "load_live_draft", spy_live)
            get_res = client.get(f"{BASE}/drafts/{refreshed['draft_ref']}")
    finally:
        install_wall_clock(case.app, orig_clock)
    assert get_res.status_code == 200 and len(seen_eval) == 1
    assert get_res.get_json()["meta"]["as_of"] == seen_eval[0].isoformat(timespec="seconds") == "2026-09-10T12:34:56"

    saved_v1 = save_scenario(case.conn, old_edited, "旧稿保存方案", "refresh-t4-save-001")
    derived_v1 = create(case, scenario_ref=saved_v1["scenario_ref"], key="refresh-t4-der-0001")
    der_prev = client.post(f"{BASE}/drafts/{derived_v1['draft_ref']}/refresh-preview", json={})
    assert der_prev.status_code == 200, der_prev.get_json()
    assert der_prev.get_json()["data"]["derivation"]["from_name"] == "基于试调方案《旧稿保存方案》的试调"
    assert der_prev.get_json()["data"]["derivation"]["carried"] == 1


def test_refresh_skips_operation_missing_in_new_official_plan(trial_case):
    """刷新到新正式计划时，若原稿中某条被调整的工序已整批结案而不在新正式计划中，则跳过并记明原因，其余照常沿用。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "miss-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    op1_ref, op2_ref = op_ref(case.conn, case.op_id), op_ref(case.conn, op2)

    d1 = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="refresh-miss-d1-01")
    d1 = move(case, d1, op1_ref, machine="M3", operator="O3", start="2026-09-10T13:00:00", key="refresh-miss-chg-01")
    d1 = move(case, d1, op2_ref, machine="M1", operator="O1", start="2026-09-10T13:00:00", key="refresh-miss-chg-02")

    report_internal(case, v1["version"], op2, 3, start="2026-09-10T08:00:00", end="2026-09-10T11:00:00", hours=3.0, machine="M2", operator="O2")
    _, v2 = run_and_adopt(case, "miss-v2", "B1", start_date="2026-09-11", evaluated_at=NOW)
    svc = service(case.conn)
    preview = svc.preview_refresh(d1["draft_ref"])
    assert preview["baseline"]["version"] == v2["version"] and preview["derivation"]["carried"] == 1
    assert len(preview["derivation"]["skipped"]) == 1
    skipped = preview["derivation"]["skipped"][0]
    assert skipped["operation_ref"] == op2_ref and "B2" in skipped["label"] and "新底稿中没有这道工序" in skipped["reason"]
    outcome = svc.refresh(d1["draft_ref"], {}, preview["write_context"]["write_token"], "refresh-miss-exec-01")
    assert outcome["result"] == "committed", outcome
    refreshed = read_draft(case.conn, outcome["data"]["draft_ref"])
    assert refreshed["derivation"] == preview["derivation"]
    assert task_by_op(refreshed, op1_ref)["machine_ref"] == case.ref("machine", "M3")


def test_create_ticket_from_v1_is_stale_after_v2_is_published_without_rebuilding_the_base(trial_case, monkeypatch):
    """R10-A9：V1 时建稿预检拿到的写票，发布 V2 后再提交建稿，在写票轻量头（签票时的最新正式计划）就报 409
    stale_write，0 次调用 load_create_base；V2 下重新预检的新票照常建稿且只重建一次底稿。"""
    case = trial_case
    intent = official(case)
    client = api(case)
    preview = client.post(f"{BASE}/drafts/preview", json=intent)
    assert preview.status_code == 200, preview.get_json()
    v1_token = preview.get_json()["data"]["write_context"]["write_token"]
    case.plan(2, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")
    case.conn.commit()

    calls = []
    real_load = trial_service.load_create_base

    def counted_load(*args, **kwargs):
        calls.append(kwargs["latest"])
        return real_load(*args, **kwargs)

    monkeypatch.setattr(trial_service, "load_create_base", counted_load)
    stale = client.post(f"{BASE}/drafts", json={"request_key": "r10-create-v1-ticket", "write_token": v1_token,
                                                "input": intent})
    assert stale.status_code == 409, stale.get_json()
    assert stale.get_json()["error"]["code"] == "stale_write"
    assert calls == []
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchTrialDrafts").fetchone()[0] == 0

    fresh = client.post(f"{BASE}/drafts/preview", json=intent)
    assert fresh.status_code == 200 and len(calls) == 1, fresh.get_json()
    created = client.post(f"{BASE}/drafts", json={
        "request_key": "r10-create-v2-ticket", "write_token": fresh.get_json()["data"]["write_context"]["write_token"],
        "input": intent,
    })
    assert created.status_code == 200, created.get_json()
    assert len(calls) == 2 and calls[-1]["version"] == 2
    created_view = client.get(f"{BASE}/drafts/{created.get_json()['data']['draft_ref']}")
    assert created_view.status_code == 200, created_view.get_json()
    assert created_view.get_json()["data"]["baseline"]["version"] == 2


def test_create_and_refresh_previews_label_the_tasks_their_issues_name(trial_case):
    """P6：建稿、另起与按现场刷新预检不含任务清单，统一返回紧凑的 ``issue_subjects``
    （``{by_task_ref, by_operation_ref}``），成员与 ``tasks`` / ``unplanned_operations`` 同形
    （``{batch_id, sequence, process_label, piece_id}``），只投影问题引用到的对象；旧 ``issue_task_labels`` 归零。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "a7-v1", "B1", "B2", start_date="2026-09-09", evaluated_at=NOW)
    svc = service(case.conn)

    clean = svc.preview_create({"base": {"plan_ref": v1["plan_ref"]}})
    assert clean["validation"]["issues"] == []
    assert clean["issue_subjects"] == {"by_task_ref": {}, "by_operation_ref": {}}
    assert "issue_task_labels" not in clean

    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r10-a7-root-0001")
    overlapped = move(case, draft, op_ref(case.conn, op2), machine="M1", operator="O1", start="2026-09-09T08:00:00",
                      key="r10-a7-overlap-01")
    saved = save_scenario(case.conn, overlapped, "带冲突方案", "r10-a7-save-0001")

    def assert_subjects(data):
        assert "issue_task_labels" not in data
        issues = data["validation"]["issues"]
        assert any("related_task_ref" in item for item in issues), data["validation"]
        named = {item[key] for item in issues for key in ("task_ref", "related_task_ref") if key in item}
        subjects = data["issue_subjects"]
        assert set(subjects) == {"by_task_ref", "by_operation_ref"}
        assert set(subjects["by_task_ref"]) == named
        assert subjects["by_operation_ref"] == {}
        assert sorted(
            (s["batch_id"], s["sequence"], s["process_label"], s["piece_id"])
            for s in subjects["by_task_ref"].values()
        ) == [("B1", 1, "Turning", None), ("B2", 1, "Turning", None)]
        assert all("task_label" not in item for item in issues)

    assert_subjects(svc.preview_create({"base": {"scenario_ref": saved["scenario_ref"]}}))
    _, v2 = run_and_adopt(case, "a7-v2", "B1", "B2", start_date="2026-09-09", evaluated_at=NOW)
    refreshed = svc.preview_refresh(overlapped["draft_ref"])
    assert refreshed["baseline"]["version"] == v2["version"] and refreshed["derivation"]["carried"] == 1
    assert_subjects(refreshed)


def test_issue_subjects_reads_unarranged_operations_directly_without_building_full_contexts(trial_case, monkeypatch):
    """P6-B6：存在未安排 operation_ref 问题时，preview_create / issue_subjects 直接按 ref 读 origin.unarranged，不调用 origin.contexts(rows)。"""
    from contextlib import nullcontext

    from core.services.workbench.facts.trial_origin import TrialOrigin
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.trial_support import report_internal

    case = trial_case
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "p6-b6-v1", "B1", start_date="2026-09-09", evaluated_at=NOW)

    # 停用 M2 让候选只排 op1、op2 落入 origin.unarranged；再在正式版 v1 对 op2 报工产生现场保护问题（带 operation_ref）。
    case.conn.execute("UPDATE Machines SET status='inactive' WHERE machine_id='M2'")
    case.conn.commit()
    accepted = case.accept(
        key="p6-b6-partial-run",
        settings=case.settings("B1", start_date="2026-09-09", end_date="2026-09-12", missing_resource_policy="exclude"),
    )
    run = WorkbenchRunWorker(case.conn, clock=lambda: NOW, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run is not None and run["state"] == "partial", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    case.conn.execute("UPDATE Machines SET status='active' WHERE machine_id='M2'")
    case.conn.commit()
    report_internal(
        case, v1["version"], op2, 1,
        start="2026-09-09T11:00:00", end="2026-09-09T12:00:00", hours=1.0,
        machine="M2", operator="O2",
    )
    unarranged_op_ref = op_ref(case.conn, op2)

    monkeypatch.setattr(TrialOrigin, "contexts", _forbid("TrialOrigin.contexts"))
    preview = service(case.conn).preview_create({"base": {"candidate_ref": cand_ref}})
    assert any(item.get("operation_ref") == unarranged_op_ref for item in preview["validation"]["issues"]), preview["validation"]
    assert preview["issue_subjects"]["by_operation_ref"] == {
        unarranged_op_ref: {
            "batch_id": "B1",
            "sequence": 2,
            "process_label": "Turning",
            "piece_id": None,
        }
    }


def test_refresh_and_derive_previews_read_only_the_admission_fragments_they_keep(trial_case, monkeypatch):
    """R10 Non-A #3：按现场刷新得出新基准、显示范围与派生来源名，从方案另起草稿得出方案名称与根来源身份：两条预检都
    不读草稿整份准入头、归档与草稿行，也不校验草稿准入；它们读草稿与方案表的语句只经 json_extract 定点取值，没有一条
    把整份 admission_json / snapshot_json 选回 Python。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "r10-narrow-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r10-narrow-d1-001")
    draft = move(case, draft, op_ref(case.conn, op2), machine="M3", operator="O3", start="2026-09-10T13:00:00",
                 key="r10-narrow-chg-001")
    saved = save_scenario(case.conn, draft, "窄读来源方案", "r10-narrow-save-01")
    _, v2 = run_and_adopt(case, "r10-narrow-v2", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)

    svc = service(case.conn)
    statements, full_read = [], []
    case.conn.set_trace_callback(statements.append)
    try:
        with monkeypatch.context() as mp:
            for name in ("draft_admission_header", "draft_archives", "draft_rows"):
                mp.setattr(WorkbenchTrialRepository, name, _forbid(name))
            mp.setattr(trial_policy, "admit_draft_header", _forbid("admit_draft_header"))
            refreshed = svc.preview_refresh(draft["draft_ref"])
            derived = svc.preview_create({"base": {"scenario_ref": saved["scenario_ref"]}})
        case.conn.set_trace_callback(full_read.append)
        read_draft(case.conn, draft["draft_ref"])
        read_scenario(case.conn, saved["scenario_ref"])
    finally:
        case.conn.set_trace_callback(None)
    assert refreshed["baseline"] == {"plan_ref": v2["plan_ref"], "version": v2["version"]}
    assert refreshed["derivation"]["from_name"] == f"正式计划 v{v1['version']}的试调"
    assert refreshed["derivation"]["carried"] == 1 and refreshed["scope"] == draft["scope"]
    assert derived["base_identity"]["plan_ref"] == v1["plan_ref"] and derived["derivation"]["from_name"] == "窄读来源方案"
    assert derived["derivation"]["carried"] == 1
    # 正对照：真实读稿、读方案整份读回准入与快照，检查器抓得到；两条预检确实定点读了这两列，却没有一条整列选回。
    for column in ("admission_json", "snapshot_json"):
        assert whole_column_reads(full_read, column), (column, full_read)
        assert any(f"json_extract({column}" in sql for sql in statements), (column, statements)
        assert whole_column_reads(statements, column) == [], column


def test_unedited_first_revision_refresh_and_derive_read_no_rows(trial_case, monkeypatch):
    """R12 Non-A #19：修订号仍是 1、建稿也没有承接净调（不是派生草稿，或承接数为 0）的草稿及从它保存的方案，按现场刷新
    与另起草稿只凭窄读的修订号和承接数得出空净调，不读草稿行、方案行；建稿承接了净调的第一版照旧逐行读出并沿用。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "r12-19-v1", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)
    untouched = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r12-19-untouched-01")
    untouched_saved = save_scenario(case.conn, untouched, "未编辑方案", "r12-19-untouched-s1")
    zero_carried = create(case, scenario_ref=untouched_saved["scenario_ref"], key="r12-19-zero-carry-1")
    assert zero_carried["derivation"]["carried"] == 0
    edited = move(case, create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="r12-19-edited-0001"),
                  op_ref(case.conn, op2), machine="M3", operator="O3", start="2026-09-10T13:00:00", key="r12-19-edit-00001")
    carried = create(case, scenario_ref=save_scenario(case.conn, edited, "改过方案", "r12-19-edited-s1")["scenario_ref"],
                     key="r12-19-carried-001")
    assert carried["derivation"]["carried"] == 1
    _, v2 = run_and_adopt(case, "r12-19-v2", "B1", "B2", start_date="2026-09-10", evaluated_at=NOW)

    svc = service(case.conn)
    with monkeypatch.context() as mp:
        for name in ("iter_draft_replay_rows", "iter_scenario_replay_rows"):
            mp.setattr(WorkbenchTrialRepository, name, _forbid(name))
        previews = [svc.preview_refresh(untouched["draft_ref"]), svc.preview_refresh(zero_carried["draft_ref"]),
                    svc.preview_create({"base": {"scenario_ref": untouched_saved["scenario_ref"]}})]
    assert [(item["derivation"]["carried"], item["derivation"]["skipped"]) for item in previews] == [(0, [])] * 3
    assert previews[0]["baseline"]["version"] == v2["version"]
    assert svc.preview_refresh(carried["draft_ref"])["derivation"]["carried"] == 1
