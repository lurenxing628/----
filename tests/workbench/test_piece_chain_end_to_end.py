"""Worker -> persisted candidate -> official -> reopened DB -> changed saved trial -> official."""

from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from tests.workbench.wb_run_support import CANDIDATE_ADOPT_INTENT as INTENT
from tests.workbench.wb_run_support import candidate_adopt_service as candidate_adoption
from tests.workbench.wb_trial_support import (
    adopt_candidate,
    adopt_trial,
    artifact,
    piece_candidate,
    read_scenario,
    saved_trial,
)
from tests.workbench.wb_trial_support import trial_adoption_service as trial_adoption
from tests.workbench.wb_trial_support import trial_case as trial_case  # noqa: F401
from tests.workbench.wb_trial_support import trial_connect as connect
from tests.workbench.wb_trial_support import trial_snapshot as snapshot


def workspace(conn, ref):
    svc = WorkbenchPlanQueryService(conn)
    with svc.read_snapshot() as context:
        loaded = svc.workspace(context, PlanReadScope(ref))
    return loaded.project()


def test_common_piece_chain_preserves_raw_source_saved_scene_and_receipts(trial_case):
    case = trial_case
    ids, run_ref, refs = piece_candidate(case)
    original_artifact = artifact(case, refs[0])
    adopted = adopt_candidate(case, refs[0])
    plan = adopted["data"]["official_plan"]
    assert plan["version"] == 1
    before = snapshot(case.conn)
    reopened = connect(case.path)
    original_connection = case.conn
    case.conn = reopened
    try:
        read = workspace(reopened, plan["plan_ref"])
        assert len(read["tasks"]) == len(ids)
        assert artifact(case, refs[0]) == original_artifact
        replay = candidate_adoption(reopened).adopt(refs[0], "expired", "ef-candidate-adopt-0001", INTENT)
        assert replay["receipt_ref"] == adopted["receipt_ref"] and replay["replayed"]
        assert snapshot(reopened) == before
        target = ids[None, 40]
        draft, changed, saved = saved_trial(case, {"plan_ref": plan["plan_ref"]}, op_id=target)
        assert draft["task_count"] == changed["task_count"] == saved["task_count"] == len(ids)
        join = next(row for row in draft["tasks"] if row["sequence"] == 40)
        assert len(join["predecessor_operation_refs"]) == 3
        assert {row["quantity"] for row in draft["tasks"] if row["piece_id"] is not None} == {1}
        assert {row["batch_quantity"] for row in draft["tasks"]} == {3}
        frozen_scene = read_scenario(reopened, saved["scenario_ref"])
        adopted_trial = adopt_trial(case, saved)
        next_plan = adopted_trial["data"]["official_plan"]
        assert next_plan["version"] == 2
        assert next_plan["source_scenario_ref"] == saved["scenario_ref"]
        assert read_scenario(reopened, saved["scenario_ref"]) == frozen_scene
        assert workspace(reopened, plan["plan_ref"])["tasks"] == read["tasks"]
        for version, source_kind in ((1, "candidate_adoption"), (2, "trial_adoption")):
            row = reopened.execute(
                "SELECT source_kind, source_ref, run_ref FROM ScheduleHistory WHERE version=?",
                (version,),
            ).fetchone()
            assert row["source_kind"] == source_kind
            assert row["run_ref"] == run_ref if version == 1 else row["source_ref"] == saved["scenario_ref"]
        current = snapshot(reopened)
        for table in (
            "Batches",
            "BatchOperations",
            "WorkbenchRunCandidates",
            "WorkbenchRunCandidateTasks",
            "WorkbenchProductionReports",
            "WorkbenchProductionReportRevisions",
        ):
            assert current[table] == before[table], table
        replay = trial_adoption(reopened).adopt(saved["scenario_ref"], "expired", "ef-piece-trial-adopt-0001", INTENT)
        assert replay["receipt_ref"] == adopted_trial["receipt_ref"] and replay["replayed"]
        assert snapshot(reopened) == current
    finally:
        case.conn = original_connection
        reopened.close()
    final_connection = connect(case.path)
    try:
        after = workspace(final_connection, next_plan["plan_ref"])
        assert {row["operation_ref"] for row in after["tasks"]} == {row["operation_ref"] for row in read["tasks"]}
        assert any(row["start"] == "2026-09-09T13:00:00" for row in after["tasks"])
        assert (
            final_connection.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()[0]
            == CURRENT_SCHEMA_VERSION
        )
    finally:
        final_connection.close()
