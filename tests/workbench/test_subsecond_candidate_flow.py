"""Real scheduling/adoption/reopen/read evidence for fractional work, never rounding."""

import json
from datetime import datetime

from core.models.duration import HOUR_US
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_run_candidate import RunCandidateReadScope
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidates import (
    WorkbenchRunCandidateQueryService,
    build_candidate_workspace_base,
    project_candidate_workspace_from_base,
)
from core.shared.local_datetime import us_to_iso
from tests.workbench.ea_zero_duration_support import adoption_service
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_support import candidate_case as _case  # noqa: F401
from tests.workbench.run_candidate_support import compute, connect
from tests.workbench.run_decision_support import FIRST_READ


def test_fractional_chain_all_candidates_adopt_reopen_and_delivery(candidate_case):
    case = candidate_case
    case.conn.execute("UPDATE Batches SET part_name='Original part'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=3600000")
    case.operation(seq=2, unit_us=0)
    case.operation(seq=3, unit_us=HOUR_US // 1000)
    case.conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES ('2026-09-09','workday',10000,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.commit()
    run_ref, refs = compute(case)
    assert 1 <= len(refs) <= 3
    receipt = json.loads(case.conn.execute(
        "SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0])
    selection = receipt["selection"]
    assert set(selection["objective_winners"]) == set(selection["target_objectives"])
    assert set(selection["objective_winners"].values()) <= set(refs)
    svc = adoption_service(case.conn)
    for ref in refs:
        preview = svc.preview(ref)
        assert preview["validation"]["can_adopt"], preview
        with candidate_read_snapshot(case.conn):
            source, candidate_dto = WorkbenchRunCandidateQueryService(case.conn).load_workspace_source(ref)
        base, _ = build_candidate_workspace_base(source, candidate_dto=candidate_dto)
        workspace = project_candidate_workspace_from_base(base, RunCandidateReadScope(ref))
        tasks = sorted(workspace["tasks"], key=lambda row: row["sequence"])
        assert len(tasks) == 3
        assert tasks[1]["start"] == tasks[1]["end"] == tasks[0]["end"]
        assert tasks[2]["start"] >= tasks[1]["end"]
        assert any(datetime.fromisoformat(row["end"]).microsecond for row in tasks)
        delivery, = workspace["delivery_risks"]["items"]
        assert delivery["risk"] == "on_time"
        assert delivery["planned_finish"] == max(row["end"] for row in tasks)
        analysis, _ = read_candidate_analysis(case.conn, ref, **FIRST_READ)
        assert analysis["metrics"]["overdue_count"]["value"] == 0
        assert analysis["metrics"]["total_tardiness_hours"]["value"] == 0
        assert analysis["baseline"]["available"] is False
    ref = selection["selected_candidate_ref"]
    expected = [
        {**dict(row), "start_time": us_to_iso(row["start_us"]), "end_time": us_to_iso(row["end_us"])}
        for row in case.conn.execute(
            "SELECT op_id, source, machine_id, operator_id, start_us, end_us, retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? ORDER BY ordinal",
            (ref,),
        )
    ]
    preview = svc.preview(ref)
    result = svc.adopt(ref, preview["write_context"]["write_token"], "subsecond-adopt-00001", INTENT)
    plan = result["data"]["official_plan"]
    reopened = connect(case.path)
    try:
        stored = {row["op_id"]: dict(row) for row in reopened.execute("SELECT * FROM Schedule WHERE version=?", (plan["version"],))}
        for row in expected:
            for field in ("start_time", "end_time"):
                assert datetime.fromisoformat(stored[row["op_id"]][field]) == datetime.fromisoformat(row[field])
        reader = WorkbenchPlanQueryService(reopened)
        with reader.read_snapshot() as context:
            loaded = reader.workspace(context, PlanReadScope(plan["plan_ref"]))
        public = loaded.project()
        assert sorted((row["start"], row["end"]) for row in public["tasks"]) == sorted(
            (row["start_time"], row["end_time"]) for row in expected)
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert list(reopened.execute("PRAGMA foreign_key_check")) == []
    finally:
        reopened.close()
