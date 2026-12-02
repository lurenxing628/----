"""Lossless trial receipts share their permanent history instead of duplicating it."""

import json
import sqlite3
from collections import Counter

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_plan_scope import PlanCatalogScope
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.plan.read_context import PlanReadContext
from core.services.workbench.trial.adoption_history import WorkbenchTrialAdoptionHistoryService
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_trial_repo import HISTORY_REFERENCE_FORMAT, WorkbenchTrialRepository
from tests.workbench.trial_adoption_support import INTENT, preview, saved_scenario
from tests.workbench.trial_adoption_support import service as adoption_service
from tests.workbench.trial_support import change, create, service
from tests.workbench.trial_support import trial_case as trial_case


def test_change_receipts_replay_original_full_history_through_every_public_reader(trial_case):
    case = trial_case
    draft = create(case)
    first = change(case, draft, operator="O1", key="trial-history-change-01")
    second = change(case, first["data"], key="trial-history-change-02")
    unchanged = change(case, second["data"], key="trial-history-change-03")
    assert first["data"]["change_history"][0]["validation"]["issues"]
    assert len(second["data"]["change_history"]) == 2
    assert unchanged["result"] == "unchanged"
    repo = WorkbenchCommandRepository(case.conn)
    for key, original, revision in (("trial-history-change-01", first, 2),
                                    ("trial-history-change-02", second, 3),
                                    ("trial-history-change-03", unchanged, 3)):
        stored = repo.get(key)
        assert stored is not None
        payload = json.loads(stored["outcome_json"])
        assert payload["data"]["change_history"] == {
            "format": HISTORY_REFERENCE_FORMAT, "draft_ref": draft["draft_ref"], "through_revision": revision}
        expected = dict(original, replayed=True)
        assert repo.public_result(stored) == expected
    assert change(case, draft, operator="O1", key="trial-history-change-01") == dict(first, replayed=True)

    # Permanent Changes and Receipts alone restore the result, even if the
    # original mutable workspace and its rows are no longer available.
    retained = sqlite3.connect(":memory:")
    retained.row_factory = sqlite3.Row
    try:
        for name in ("WorkbenchTrialChanges", "WorkbenchCommandReceipts"):
            declaration = case.conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()[0]
            retained.execute(declaration)
            rows = case.conn.execute('SELECT * FROM "' + name + '"').fetchall()
            retained.executemany('INSERT INTO "' + name + '" VALUES (' + ",".join("?" for _ in rows[0]) + ")", rows)
        retained.commit()
        retained_repo = WorkbenchCommandRepository(retained)
        assert retained_repo.public_result(retained_repo.get("trial-history-change-01")) == dict(first, replayed=True)
        value = {"task_ref": draft["tasks"][0]["task_ref"], "machine_ref": case.ref("machine", "M2"),
                 "operator_ref": case.ref("operator", "O1"), "start": "2026-09-09T13:00:00"}
        assert service(retained).change(draft["draft_ref"], value, "expired-token", "trial-history-change-01") == dict(first, replayed=True)
    finally:
        retained.close()


def test_repeated_historical_validation_is_decoded_once_per_read(trial_case, monkeypatch):
    from data.repositories import workbench_trial_repo

    case = trial_case
    draft = create(case)
    first = change(case, draft)["data"]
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
    changed = change(case, draft, start="2026-09-09T14:00:00", key="trial-batch-history-change-02")["data"]
    second_saved = service(case.conn).save(changed["draft_ref"], {"name": "Second saved trial"},
        changed["write_context"]["write_token"], "trial-batch-history-save-02")["data"]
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
