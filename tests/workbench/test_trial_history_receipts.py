"""Trial write receipts are minimal scalars stored as first written; full history is read from the draft."""

from collections import Counter

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_plan_scope import PlanCatalogScope
from core.models.workbench_trial_codec import load_object
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from core.shared.strict_json import canonical_json
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository
from tests.workbench.trial_adoption_support import INTENT, preview, saved_scenario
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import change, changed, create, read_draft, read_scenario, service, written_draft
from tests.workbench.trial_support import trial_case as trial_case


def _stored_payload(outcome):
    """The bytes a command receipt stores for ``outcome``: its first response, as written."""
    return canonical_json({key: outcome[key] for key in ("result", "data", "warnings")})


def test_change_receipts_are_minimal_scalars_replayed_byte_identically_and_history_reads_from_the_draft(trial_case):
    """改稿回执只带 {draft_ref, revision, status, cascaded_successor_count} 四个标量，原样存进回执表；草稿之后再改也不改写
    旧回执，同一操作编号重放读回同一份字节。完整变更记录只由 GET 草稿读出，且前缀稳定。"""
    case = trial_case
    draft = create(case)
    repo = WorkbenchCommandRepository(case.conn)
    first = change(case, draft, operator="O1", key="trial-history-change-01")
    first_bytes = repo.get("trial-history-change-01")["outcome_json"]
    after_first = read_draft(case.conn, draft["draft_ref"])
    second = change(case, after_first, key="trial-history-change-02")
    after_second = read_draft(case.conn, draft["draft_ref"])
    unchanged = change(case, after_second, key="trial-history-change-03")
    assert [outcome["result"] for outcome in (first, second, unchanged)] == ["committed", "committed", "unchanged"]
    for key, outcome, revision in (("trial-history-change-01", first, 2),
                                   ("trial-history-change-02", second, 3),
                                   ("trial-history-change-03", unchanged, 3)):
        assert outcome["data"] == {"draft_ref": draft["draft_ref"], "revision": revision, "status": "editing",
                                   "cascaded_successor_count": 0}, outcome
        stored = repo.get(key)
        assert stored["outcome_json"] == _stored_payload(outcome)
        assert repo.public_result(stored) == dict(outcome, replayed=True)
    assert change(case, draft, operator="O1", key="trial-history-change-01") == dict(first, replayed=True)
    assert repo.get("trial-history-change-01")["outcome_json"] == first_bytes

    final = read_draft(case.conn, draft["draft_ref"])
    assert len(after_first["change_history"]) == 1 and after_first["change_history"][0]["validation"]["issues"]
    assert len(after_second["change_history"]) == 2
    assert after_second["change_history"][:1] == after_first["change_history"]
    assert final["change_history"] == after_second["change_history"]


def test_repeated_historical_validation_is_decoded_once_per_read(trial_case, monkeypatch):
    from data.repositories import workbench_trial_repo

    case = trial_case
    draft = create(case)
    first = changed(case, draft)
    change(case, first, start="2026-09-10T08:00:00", key="trial-history-change-02")
    texts = [row[0] for row in case.conn.execute("SELECT validation_json FROM WorkbenchTrialChanges ORDER BY revision")]
    assert len(texts) == 2 and texts[0] == texts[1]
    decoded, original = Counter(), workbench_trial_repo.load_object

    def load_once(text):
        decoded[text] += 1
        return original(text)

    monkeypatch.setattr(workbench_trial_repo, "load_object", load_once)
    history = WorkbenchTrialRepository(case.conn).public_history(draft["draft_ref"])
    assert len(history) == 2 and history[0]["validation"] == original(texts[0])
    assert decoded[texts[0]] == 1
    WorkbenchTrialRepository(case.conn).public_history(draft["draft_ref"])
    assert decoded[texts[0]] == 2  # Request-local reuse never masks later reads.


def test_real_adoptions_batch_history_reads(trial_case, monkeypatch):
    case = trial_case
    first_saved = saved_scenario(case)
    first = adoption_service(case.conn).adopt(first_saved["scenario_ref"], preview(case, first_saved),
        "trial-batch-history-adopt-01", INTENT)
    draft = create(case, {"base": {"plan_ref": first["data"]["official_plan"]["plan_ref"]}},
                   key="trial-batch-history-create-02")
    moved_draft = changed(case, draft, start="2026-09-09T14:00:00", key="trial-batch-history-change-02")
    second_saved = service(case.conn).save(moved_draft["draft_ref"], {"name": "Second saved trial"},
        moved_draft["write_context"]["write_token"], "trial-batch-history-save-02")["data"]
    second = adoption_service(case.conn).adopt(second_saved["scenario_ref"], preview(case, second_saved),
        "trial-batch-history-adopt-02", INTENT)
    versions = [result["data"]["official_plan"]["version"] for result in (first, second)]
    plan_refs = [result["data"]["official_plan"]["plan_ref"] for result in (first, second)]
    keys = ["trial-batch-history-adopt-01", "trial-batch-history-adopt-02"]
    statements = []
    case.conn.set_trace_callback(statements.append)
    try:
        with TransactionManager(case.conn).transaction():
            context = PlanReadContext(case.conn)
            with context.read_scope():
                page, next_seek = WorkbenchPlanQueryService(case.conn).catalog_page(
                    context, PlanCatalogScope(size=20)
                )
    finally:
        case.conn.set_trace_callback(None)
    assert next_seek is None
    assert [(row["version"], row["plan_ref"], row["is_current_official"]) for row in page["plans"][:2]] == [
        (versions[1], plan_refs[1], True),
        (versions[0], plan_refs[0], False),
    ]
    histories = [sql.upper() for sql in statements if "FROM SCHEDULEHISTORY" in sql.upper()]
    assert len(histories) == 1 and "SELECT VERSION, PLAN_REF FROM SCHEDULEHISTORY" in histories[0]
    assert "ORDER BY VERSION DESC LIMIT 21" in histories[0]
    assert not any("PRAGMA_SCHEMA_VERSION" in sql.upper() for sql in statements)

    statements.clear()
    case.conn.set_trace_callback(statements.append)
    try:
        history, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
            first_saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
        )
    finally:
        case.conn.set_trace_callback(None)
    entry = history["items"][0]
    assert history["total_adoptions"] == 1
    assert entry["committed_plan"]["plan_ref"] == plan_refs[0]
    assert "official_plan" not in entry
    assert entry["current_state"] == "historical" and entry["adoption"]["reason"] == INTENT["reason"]
    assert "evidence_gaps" not in entry
    # Every receipt keeps its original intent, so the reader never scans the whole history table.
    assert not any("FROM SCHEDULEHISTORY" in sql.upper() and "WHERE" not in sql.upper() for sql in statements)
    assert adoption_service(case.conn).adopt(first_saved["scenario_ref"], "expired-token", keys[0], INTENT) == dict(first, replayed=True)


def test_save_receipt_is_minimal_and_replays_byte_identically_after_later_changes(trial_case):
    """A19：trial.save 回执只带 {draft_ref, scenario_ref, name}；之后继续改稿不改写旧保存回执，同一操作编号重放读回同一份字节。"""
    case = trial_case
    draft = create(case, key="save-hist-ref-create-01")
    after_change_1 = changed(case, draft, start="2026-09-09T12:00:00", key="save-hist-ref-change-01")
    assert after_change_1["revision"] == 2

    save_req = "save-hist-ref-save-01"
    saved = service(case.conn).save(
        after_change_1["draft_ref"],
        {"name": "修订2保存方案"},
        after_change_1["write_context"]["write_token"],
        save_req,
    )
    assert saved["result"] == "committed", saved
    assert saved["data"] == {"draft_ref": draft["draft_ref"], "scenario_ref": saved["data"]["scenario_ref"],
                             "name": "修订2保存方案"}
    cmd_repo = WorkbenchCommandRepository(case.conn)
    assert cmd_repo.get(save_req)["outcome_json"] == _stored_payload(saved)

    # 后续在修订 2 上再改一次升到修订 3（历史记录增至 2 条）。
    after_change_2 = changed(
        case, after_change_1, start="2026-09-09T13:00:00", key="save-hist-ref-change-02"
    )
    assert after_change_2["revision"] == 3
    assert len(after_change_2["change_history"]) == 2
    # 修订 2 存下的方案只读到它保存时的变更记录前缀，之后的改稿不进它的历史。
    saved_view = read_scenario(case.conn, saved["data"]["scenario_ref"])
    assert saved_view["change_history"] == after_change_1["change_history"] == after_change_2["change_history"][:1]
    # 草稿准入只存基线的身份与冻结段，排程行由它的归档 Schedule 表交出，不重复存一份。
    admission = load_object(case.conn.execute(
        "SELECT admission_json FROM WorkbenchTrialDrafts WHERE draft_ref=?", (draft["draft_ref"],)).fetchone()[0])
    assert set(admission["baseline"]) == {"plan_ref", "version", "frozen_segments"}

    stored = cmd_repo.get(save_req)
    assert stored["outcome_json"] == _stored_payload(saved)
    assert cmd_repo.public_result(stored) == dict(saved, replayed=True)
    replayed_svc = service(case.conn).save(
        after_change_1["draft_ref"], {"name": "修订2保存方案"}, "expired-token", save_req
    )
    assert replayed_svc == dict(saved, replayed=True)


def test_adoption_history_exposes_direct_source_name_only_for_scenario_derived_lineage(trial_case):
    """A06：由父试调方案派生的采用历史返回 base={'scenario_ref': S1}、direct_source_name='一稿方案' 及根 base_identity；
    直接从正式计划或刷新草稿保存采用的 direct_source_name 为 None。"""
    case = trial_case
    root_draft = create(case, key="lineage-root-create-01")
    root_plan_ref = root_draft["base"]["plan_ref"]
    s1 = service(case.conn).save(
        root_draft["draft_ref"],
        {"name": "一稿方案"},
        root_draft["write_context"]["write_token"],
        "lineage-root-save-01",
    )["data"]

    # 1. 从父试调方案 S1 派生草稿 -> 保存子方案 S2 -> 正式采用。
    child_draft = create(case, scenario_ref=s1["scenario_ref"], key="lineage-child-create-01")
    child_moved = changed(case, child_draft, start="2026-09-09T13:00:00", key="lineage-child-change-01")
    s2 = service(case.conn).save(
        child_moved["draft_ref"],
        {"name": "二稿派生方案"},
        child_moved["write_context"]["write_token"],
        "lineage-child-save-01",
    )["data"]
    adopted_s2 = adoption_service(case.conn).adopt(
        s2["scenario_ref"], preview(case, s2), "lineage-child-adopt-01", INTENT
    )
    assert adopted_s2["result"] == "committed"

    derived_hist, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        s2["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    derived_source = derived_hist["source"]
    assert derived_source["base"] == {"scenario_ref": s1["scenario_ref"]}
    assert derived_source["direct_source_name"] == "一稿方案"
    assert derived_source["base_identity"]["kind"] == "official"
    assert derived_source["base_identity"]["plan_ref"] == root_plan_ref

    # 2. 直接基于正式计划（以及刷新草稿）保存并采用：direct_source_name 为 None。
    direct_draft = create(
        case,
        {"base": {"plan_ref": adopted_s2["data"]["official_plan"]["plan_ref"]}},
        key="lineage-direct-create-01",
    )
    direct_saved = service(case.conn).save(
        direct_draft["draft_ref"],
        {"name": "直出正式方案"},
        direct_draft["write_context"]["write_token"],
        "lineage-direct-save-01",
    )["data"]
    adopted_direct = adoption_service(case.conn).adopt(
        direct_saved["scenario_ref"], preview(case, direct_saved), "lineage-direct-adopt-01", INTENT
    )
    assert adopted_direct["result"] == "committed"
    direct_hist, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        direct_saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    assert direct_hist["source"]["base"] == {"plan_ref": adopted_s2["data"]["official_plan"]["plan_ref"]}
    assert direct_hist["source"]["direct_source_name"] is None
    assert direct_hist["source"]["base_identity"]["plan_ref"] == adopted_s2["data"]["official_plan"]["plan_ref"]

    # 3. 刷新派生草稿到最新正式计划后保存采用：刷新后来源已变为最新正式计划，direct_source_name 为 None。
    ref_prev = service(case.conn).preview_refresh(child_moved["draft_ref"])
    refreshed = written_draft(service(case.conn), service(case.conn).refresh(
        child_moved["draft_ref"],
        {},
        ref_prev["write_context"]["write_token"],
        "lineage-refresh-01",
    ))
    ref_saved = service(case.conn).save(
        refreshed["draft_ref"],
        {"name": "刷新后方案"},
        refreshed["write_context"]["write_token"],
        "lineage-refresh-save-01",
    )["data"]
    adopted_ref = adoption_service(case.conn).adopt(
        ref_saved["scenario_ref"], preview(case, ref_saved), "lineage-refresh-adopt-01", INTENT
    )
    assert adopted_ref["result"] == "committed"
    ref_hist, _ = WorkbenchTrialAdoptionHistoryService(case.conn).read(
        ref_saved["scenario_ref"], status="all", page=1, size=20, bind_snapshot=lambda _scope, content: content
    )
    assert ref_hist["source"]["base"] == {"plan_ref": adopted_direct["data"]["official_plan"]["plan_ref"]}
    assert ref_hist["source"]["direct_source_name"] is None
