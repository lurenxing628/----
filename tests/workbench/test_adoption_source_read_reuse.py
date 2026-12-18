"""Real adoption reads reuse frozen inputs and snapshot scopes without notary reproof."""

import json
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime

import pytest

from core.infrastructure.connection_guards import query_only
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.models.workbench_load_limits import MAX_WINDOW_RESPONSE_BYTES
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.dashboard.analysis import read_dashboard_analysis
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.ledger_plan_binds_support import ledger_plan_binds
from tests.workbench.plan_adoption_baseline_support import adopt_candidate
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_service
from tests.workbench.trial_support import batch_command, snapshot
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


@pytest.fixture
def adopted_versions(trial_case):
    case = trial_case
    first = adopt_candidate(case, "reuse-first")
    withdraw_batch(case.conn, "B1")
    batch_command(case, "B1", quantity=5)
    second = adopt_candidate(case, "reuse-second")
    return case, first, second


def _workspace(case, plan):
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        loaded = reader.workspace(context, PlanReadScope(plan["plan_ref"]))
        state = context.state
    return loaded.project(), state


def _baseline(case, plan):
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as context:
        loaded = reader.baseline_comparison(context, PlanReadScope(plan["plan_ref"]))
        state = context.state
    return loaded.project(), state


def test_candidate_and_trial_adoption_reuse_frozen_inputs(trial_case, monkeypatch):
    from core.services.workbench.facts.captured_resources import CapturedResourceFacts
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.run.candidate_adoption_validation import validate_adoption
    from tests.workbench.run_candidate_adoption_support import candidate
    from tests.workbench.trial_adoption_support import saved_scenario
    from tests.workbench.trial_adoption_support import service as trial_adoption_service

    case = trial_case
    successor = case.operation(seq=2)
    case.plan(1, [case.op_id], end="2026-09-09T11:00:00")
    case.conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,"
        "allow_normal,allow_urgent,periods_json) VALUES ('2026-09-09','workday',10000,'yes','yes',"
        "'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES ('M1','machine','M1','2026-09-09 16:00:00','2026-09-09 17:00:00',?,?,"
        "'maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 16)), datetime_to_us(datetime(2026, 9, 9, 17))),
    )
    case.conn.commit()
    ref = candidate(case, case.settings(hold_window={"start": "2026-09-09T09:00:00", "end": "2026-09-09T09:01:00"}))
    saved = saved_scenario(case, {"base": {"candidate_ref": ref}}, changed=False)
    before, changes = snapshot(case.conn), case.conn.total_changes
    resource_inits = []
    original_resource_init = CapturedResourceFacts.__init__

    def count_resource_init(self, tables, *, operators):
        resource_inits.append(True)
        original_resource_init(self, tables, operators=operators)

    monkeypatch.setattr(CapturedResourceFacts, "__init__", count_resource_init)
    downtime_reads = []
    original_read_table = ProductionFactsCapture._read_table

    def count_downtime_read(self, name):
        if name == "MachineDowntimes":
            downtime_reads.append(True)
        return original_read_table(self, name)

    monkeypatch.setattr(ProductionFactsCapture, "_read_table", count_downtime_read)

    evidence = validate_adoption(case.conn, ref, clock=datetime.now)
    assert {seed["op_id"] for seed in evidence.prepared.seeds.seed_results} == {case.op_id}
    # 候选任务记下的保留原因与采用时重建的准入同一规则：时段保留的是不重排时段保留，其余照常重排。
    assert {task["op_id"]: task["retention_reason"] for task in evidence.tasks} == {case.op_id: "hold_window", successor: "none"}
    rows = {row.op_id: row for row in evidence.payload.schedule_rows}
    assert rows[case.op_id].start_time == datetime(2026, 9, 9, 8)
    assert rows[case.op_id].end_time == datetime(2026, 9, 9, 11)
    assert rows[successor].start_time >= rows[case.op_id].end_time
    # 一次采用只有一份生产捕获物化停机表，各项停机核对共用它读到的这一份。
    assert len(resource_inits) == len(downtime_reads) == 1

    resource_inits.clear()
    downtime_reads.clear()
    preview = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"], preview
    # 试调预检同样只物化一次停机表。
    assert (len(resource_inits), len(downtime_reads)) == (1, 1)
    assert snapshot(case.conn) == before and case.conn.total_changes == changes


def _plan_head(plan):
    return None if plan is None else (plan["plan_ref"], plan["version"])


def _counted_current_execution_plan(monkeypatch):
    """台账另查当前正式计划（``execution_ledger_adapter.current_execution_plan``）的每次调用。"""
    from core.services.scheduler.execution import execution_ledger_adapter

    calls = []
    original = execution_ledger_adapter.current_execution_plan

    def counted(catalog):
        calls.append(catalog)
        return original(catalog)

    monkeypatch.setattr(execution_ledger_adapter, "current_execution_plan", counted)
    return calls


@contextmanager
def _live_snapshots(monkeypatch, *, count, head):
    """``with`` 里恰好打开 ``count`` 个在线读快照（``LivePreflightFacts.open``），每个的台账恰好注入一次、注入的就是现场
    正式头 ``head``（``(plan_ref, version)``，还没有正式计划时为 None）。"""
    with ledger_plan_binds(monkeypatch) as recorded:
        yield
    assert recorded.live_snapshots() == [[head]] * count


def _run_candidate(case, suffix):
    accepted = case.accept(key="plan-head-run-request-" + suffix)
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def test_run_admission_binds_the_official_head_once_per_live_snapshot_and_the_worker_none(trial_case, monkeypatch):
    """排产检查、受理预览与受理各开一个在线读快照，按它读到的最新正式头给台账注入一次当前正式计划（还没有正式计划时
    为 None），台账不再另查；worker 只在已准入归档上计算，不开在线事实，也不给台账注入。"""
    case = trial_case
    plan_reads = _counted_current_execution_plan(monkeypatch)
    with _live_snapshots(monkeypatch, count=3, head=None):
        accepted = case.accept(key="plan-head-run-request-none")

    with ledger_plan_binds(monkeypatch) as recorded:
        run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
            accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    assert (recorded.live_facts, recorded.binds) == ([], [])

    first = adopt_candidate(case, "plan-head-first")
    with _live_snapshots(monkeypatch, count=3, head=_plan_head(first)):
        case.accept(key="plan-head-run-request-first")
    assert (first["version"], plan_reads) == (1, [])


def test_candidate_adoptions_bind_the_official_head_their_read_snapshot_holds(trial_case, monkeypatch):
    """候选采用的预览与提交各开一个在线读快照，按它读到的最新正式头给台账注入一次当前正式计划：新鲜采用、异版（v1
    上生成的候选在 v2 发布后）与同版但工作已变时都是这样；异版时注入的是现场 v2，预览与提交都按过期 409 拒绝。"""
    case = trial_case
    plan_reads = _counted_current_execution_plan(monkeypatch)
    adopter = candidate_service(case.conn)
    fresh = _run_candidate(case, "fresh")
    with _live_snapshots(monkeypatch, count=1, head=None):
        token = adopter.preview(fresh)["write_context"]["write_token"]
    with _live_snapshots(monkeypatch, count=1, head=None):
        first = adopter.adopt(fresh, token, "plan-head-adopt-request-fresh", INTENT)["data"]["official_plan"]

    behind = _run_candidate(case, "behind")
    with _live_snapshots(monkeypatch, count=1, head=_plan_head(first)):
        behind_token = adopter.preview(behind)["write_context"]["write_token"]
    second = adopt_candidate(case, "plan-head-second")
    with _live_snapshots(monkeypatch, count=1, head=_plan_head(second)):
        with pytest.raises(WorkbenchCommandRejected) as stale_preview:
            adopter.preview(behind)
    with _live_snapshots(monkeypatch, count=1, head=_plan_head(second)):
        with pytest.raises(WorkbenchCommandRejected) as stale_adoption:
            adopter.adopt(behind, behind_token, "plan-head-adopt-request-behind", INTENT)
    for stale in (stale_preview, stale_adoption):
        assert (stale.value.code, stale.value.status) == ("snapshot_stale", 409)
        assert str(stale.value).startswith("排产时的正式计划已经变了")

    changed = _run_candidate(case, "changed")
    withdraw_batch(case.conn, "B1")
    with _live_snapshots(monkeypatch, count=1, head=_plan_head(second)):
        with pytest.raises(WorkbenchCommandRejected) as stale_work:
            adopter.preview(changed)
    assert stale_work.value.code == "snapshot_stale" and str(stale_work.value).startswith("排产之后，排产范围")
    latest = case.conn.execute('SELECT plan_ref, version FROM "ScheduleHistory" ORDER BY version DESC LIMIT 1').fetchone()
    assert (tuple(latest), first["version"], second["version"], plan_reads) == (_plan_head(second), 1, 2, [])


def test_full_workspace_keeps_two_version_quantities_and_exact_output(adopted_versions):
    case, first, second = adopted_versions
    history_row = case.conn.execute(
        "SELECT source_ref, run_ref FROM ScheduleHistory WHERE version=?",
        (second["version"],),
    ).fetchone()
    artifact = json.loads(
        case.conn.execute(
            "SELECT artifact_json FROM WorkbenchRunCandidates WHERE candidate_ref=? AND run_ref=?",
            (history_row["source_ref"], history_row["run_ref"]),
        ).fetchone()[0]
    )
    before, changes = snapshot(case.conn), case.conn.total_changes
    data, state = _workspace(case, second)
    baseline = data["projections"]["baseline"]
    assert baseline["state"] == "available" and baseline["baseline_plan"]["plan_ref"] == first["plan_ref"]
    provenance = data["provenance"]
    assert provenance["source_kind"] == "candidate_adoption"
    assert provenance["baseline"]["baseline_ref"] == first["plan_ref"]
    assert provenance["baseline"]["version"] == first["version"]
    assert provenance["baseline"]["captured_at"] == provenance["accepted_at"]
    assert provenance["algorithm"]["mode"] == "greedy" and provenance["source_label"] == artifact["label"]
    assert "evaluations" not in provenance["algorithm"]
    assert provenance["source_ref"] == history_row["source_ref"] and provenance["run_ref"] == history_row["run_ref"]
    assert provenance["run_ref"] and provenance["source_ref"] and provenance["adopted_at"]
    assert data["tasks"][0]["quantity"] == 5
    assert baseline["item_count"] == 1 and baseline["items"] == [] and baseline["items_complete"] is False
    baseline_detail, baseline_state = _baseline(case, second)
    assert baseline_state == state and baseline_detail["comparison_scope"]["scope"] == data["scope"]
    assert baseline_detail["items_complete"] is True and baseline_detail["item_count"] == 1
    assert baseline_detail["items"][0]["before"]["quantity"] == 3
    assert baseline_detail["items"][0]["after"] == {"task_ref": data["tasks"][0]["task_ref"]}
    assert len(canonical_json(data).encode("utf-8")) <= MAX_WINDOW_RESPONSE_BYTES
    repeated_data, repeated_state = _workspace(case, second)
    assert canonical_json(data) == canonical_json(repeated_data) and state == repeated_state
    assert snapshot(case.conn) == before and case.conn.total_changes == changes


def test_dashboard_keeps_frozen_quantity_across_live_batch_edits(adopted_versions):
    case, _, second = adopted_versions
    withdraw_batch(case.conn, "B1")
    batch_command(case, "B1", quantity=7)
    before, changes = snapshot(case.conn), case.conn.total_changes
    data, *_ = read_dashboard_analysis(
        case.conn,
        second["plan_ref"],
        query=DashboardAnalysisQuery("timeline"),
        as_of=datetime.now().replace(microsecond=0),
    )
    assert data["tasks"][0]["quantity"] == data["tasks"][0]["batch_quantity"] == 5
    assert data["tasks"][0]["quantity_basis"] == "run_admission"
    assert snapshot(case.conn) == before and case.conn.total_changes == changes


def test_nested_query_only_restores_readonly_on_exception():
    first, second = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
    try:
        first.execute("BEGIN")
        second.execute("BEGIN")
        with pytest.raises(ValueError, match="scope exit"):
            with query_only(first):
                with query_only(second), query_only(first):
                    with pytest.raises(sqlite3.OperationalError, match="readonly"):
                        first.execute("CREATE TABLE forbidden(value)")
                    with pytest.raises(sqlite3.OperationalError, match="readonly"):
                        second.execute("CREATE TABLE forbidden(value)")
                # 同连接的内层作用域退出不关外层的只读开关。
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    first.execute("CREATE TABLE forbidden(value)")
                raise ValueError("scope exit")
        assert first.execute("PRAGMA query_only").fetchone()[0] == 0
        assert second.execute("PRAGMA query_only").fetchone()[0] == 0
    finally:
        first.close()
        second.close()


def test_candidate_store_reuses_instance_local_facts_without_global_cache_retention(adopted_versions):
    from core.services.workbench.facts import candidate_archive, candidate_store
    from core.services.workbench.run.decision_source import DecisionSource

    case, _, second = adopted_versions
    history_row = case.conn.execute(
        "SELECT source_ref, run_ref FROM ScheduleHistory WHERE version=?", (second["version"],)
    ).fetchone()
    candidate_ref, run_ref = history_row["source_ref"], history_row["run_ref"]
    before, changes = snapshot(case.conn), case.conn.total_changes

    with TransactionManager(case.conn).transaction():
        store = candidate_store.CandidateStore(case.conn)
        saved, candidate = candidate_archive.read_adoption_candidate(candidate_ref, store=store)
        scope, _, _ = candidate_archive.prove_adoption_scope(saved, candidate)
        first_capture, first_facts = saved.capture, saved.facts
        assert store.capture(run_ref) is first_capture
        assert store.generation_facts(first_capture) is first_facts
        decision = DecisionSource(store, run_ref)
        assert decision.facts is first_facts
        assert scope

        # A separate CandidateStore instance does not retain cross-request global caches.
        separate_store = candidate_store.CandidateStore(case.conn)
        separate_capture = separate_store.capture(run_ref)
        assert separate_capture is not first_capture
        assert separate_store.generation_facts(separate_capture) is not first_facts

    dto, _ = _workspace(case, second)
    original_strategy = candidate_store.CandidateStore(case.conn).candidate(candidate_ref)["artifact"]["origin"][
        "strategy"
    ]
    dto["provenance"]["algorithm"]["origin"]["strategy"] = "mutated-strategy"
    assert (
        candidate_store.CandidateStore(case.conn).candidate(candidate_ref)["artifact"]["origin"]["strategy"]
        == original_strategy
    )
    fresh_dto, _ = _workspace(case, second)
    assert fresh_dto["provenance"]["algorithm"]["origin"]["strategy"] == original_strategy
    assert snapshot(case.conn) == before and case.conn.total_changes == changes
