"""正式计划前滚结案：整批台账完工且不晚于排产起点的批次退出新正式计划；排程行准确记下基准类别。"""

from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models import external_context as external_context_module
from core.models.workbench_batch_query import batch_scope
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts import preflight_checks
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.production_capture import resolve_active_scope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import LivePreflightFacts, PreflightFactsView
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_preflight_facts_repo import WorkbenchPreflightFactsRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_compute_support import compute_run
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


def _candidate(case, key, *batches, **settings):
    accepted = case.accept(key="closeout-run-request-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return read_candidate_source(CandidateStore(case.conn), run["candidates"][0]["candidate_ref"]).candidate["candidate_ref"]


def _adopt(case, key, ref):
    adopter = service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(ref, checked["write_context"]["write_token"], "closeout-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _preflight(case, *batches, **settings):
    return project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings(*batches, **settings),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))


def _closeout_blockers(data):
    return [item["batch_ref"] for item in data["blockers"] if item["code"] == "batch_already_closed_out"]


def _statuses(case, data):
    refs = {row[0]: row[1] for row in case.conn.execute(
        "SELECT ref, CAST(source_key AS INTEGER) FROM WorkbenchPlanSourceRefs WHERE active=1")}
    return {refs[row["operation_ref"]]: row for row in data["tasks"]}


def _rows(case, version):
    return {row[0]: row[1:] for row in case.conn.execute(
        "SELECT op_id, batch_id, basis_kind, retention_reason FROM Schedule WHERE version=? ORDER BY op_id", (version,))}


def _complete(case, version, op_id):
    """逐次报工把这道工序报完：数量等于批次数量（3），2026-09-09 08:00 开工、10:00 完工。"""
    outcome = case.command("create", case.task(version, op_id), case.values(3))
    assert outcome["result"] == "committed", outcome


def _two_batches_with_b1_complete(case):
    case.batch("B2")
    op_b = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2"))
    _complete(case, v1["version"], case.op_id)
    return v1, op_b


def test_adoption_records_execution_seed_and_planned_basis(candidate_case):
    case = candidate_case
    op2 = case.operation("B1", seq=2)
    case.conn.commit()
    v1 = _adopt(case, "basis-v1", _candidate(case, "basis-v1", "B1"))
    assert {kind for _batch, kind, _retention in _rows(case, v1["version"]).values()} == {"planned"}
    _complete(case, v1["version"], case.op_id)
    # 第 2 道还没报工，整批没完工：B1 不结案，已完工的第 1 道按实际沿用为执行种子，由报工保护。
    v2 = _adopt(case, "basis-v2", _candidate(case, "basis-v2", "B1", start_date="2026-09-10"))
    assert _rows(case, v2["version"]) == {
        case.op_id: ("B1", "execution_seed", "report_protected"),
        op2: ("B1", "planned", "none"),
    }


def test_batch_closed_out_before_window_start_leaves_the_next_official_plan(candidate_case):
    case = candidate_case
    _v1, op_b = _two_batches_with_b1_complete(case)
    # B1 在 2026-09-09 10:00 整批完工，新排产从 2026-09-10 起：B1 已结案，只排 B2 也覆盖了活跃正式范围。
    v2 = _adopt(case, "closed-v2", _candidate(case, "closed-v2", "B2", start_date="2026-09-10"))
    assert _rows(case, v2["version"]) == {op_b: ("B2", "planned", "none")}
    head = case.conn.execute("SELECT batch_count, op_count FROM ScheduleHistory WHERE version=?",
                             (v2["version"],)).fetchone()
    assert tuple(head) == (1, 1)

    # 已结案退出的批次再勾进排产：预检按批次阻断，说明它已退出当前正式计划；它的工序照常按已完工保护列出。
    data = _preflight(case, "B1", "B2", start_date="2026-09-11")
    assert _closeout_blockers(data) == [case.ref("batch", "B1")]
    assert _statuses(case, data)[case.op_id]["status"] == "protected"


def test_batch_left_out_of_the_official_plan_unfinished_is_not_closed_out(candidate_case):
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    # B1 因整批待料从未排入正式计划（v1 只排齐套的 B2）；到料后再勾选进排产不算结案退出。
    case.conn.execute("UPDATE Batches SET ready_status='no' WHERE batch_id='B1'")
    case.conn.commit()
    v1 = _adopt(case, "unready-v1", _candidate(case, "unready-v1", "B2", start_date="2026-09-09"))
    assert "B1" not in {batch for batch, *_ in _rows(case, v1["version"]).values()}
    case.conn.execute("UPDATE Batches SET ready_status='yes' WHERE batch_id='B1'")
    case.conn.commit()
    data = _preflight(case, "B1", "B2", start_date="2026-09-11")
    assert _closeout_blockers(data) == []
    assert _statuses(case, data)[case.op_id]["status"] == "eligible"


def test_batch_finished_after_window_start_stays_in_the_active_official_scope(candidate_case):
    case = candidate_case
    _two_batches_with_b1_complete(case)
    # 排产起点 2026-09-09 00:00 早于 B1 的完工时刻，B1 仍在在用底盘且未结案：只勾 B2 也会自动带入 B1，
    # 候选覆盖完整活跃范围并可直接采用，B1 已完工工序沿用为执行种子。
    v2 = _adopt(case, "active-v2", _candidate(case, "active", "B2", start_date="2026-09-09"))
    assert _rows(case, v2["version"])[case.op_id] == ("B1", "execution_seed", "report_protected")


def test_selected_batch_closed_out_at_window_start_is_left_out_of_the_adopted_plan(candidate_case):
    case = candidate_case
    _v1, op_b = _two_batches_with_b1_complete(case)
    # B1 仍在 v1 里、又被一起勾选：它在 2026-09-10 起点前已整批完工，采用时退出新正式计划。
    data = _preflight(case, "B1", "B2", start_date="2026-09-10")
    assert _closeout_blockers(data) == []
    assert _statuses(case, data)[case.op_id]["status"] == "protected"
    v2 = _adopt(case, "selected-v2", _candidate(case, "selected-v2", "B1", "B2", start_date="2026-09-10"))
    assert _rows(case, v2["version"]) == {op_b: ("B2", "planned", "none")}


def test_batch_list_and_projection_agree_completion_comes_only_from_the_ledger(candidate_case):
    case = candidate_case
    reader = WorkbenchBatchQueryService(case.conn, as_of=datetime.now())
    scope = batch_scope({"query": "B1"})

    def observed():
        candidates = reader.facts.listing.query_candidates_stage1(scope)
        (entity,) = reader.read_page(scope)[0]["entities"]
        return candidates[0]["derived_status"], entity["status"], entity["all_operations_complete"]

    assert observed() == ("pending", "pending", False)
    v1 = _adopt(case, "ledger-v1", _candidate(case, "ledger-v1", "B1"))
    _complete(case, v1["version"], case.op_id)
    assert observed() == ("completed", "completed", True)


def _merged_external_plan(case):
    """零件 P_EXT 的第 10、20 道是同一合并外协组（整组 2 天），第 30 道单独外协；按模板复制成批次 EXT 并排入 v1。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',172800000000,'S1');
    """)
    for seq in (10, 20, 30):
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
                     "VALUES ('P_EXT',?,'EXT','External','external','S1',86400000000,?)", (seq, "G1" if seq < 30 else None))
    conn.commit()
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(rows, facts=facts, groups=groups))])
    ids = [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")]
    first, second, single = ids
    publish_official_plan(conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": single, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-11T00:00:00", "end_time": "2026-09-12T00:00:00"},
    ])
    conn.commit()
    return ids


def test_merged_external_member_derived_from_the_group_actual_is_recorded_as_group_actual_derived(run_case):
    case = run_case
    first, second, single = _merged_external_plan(case)
    # 合并组第 10 道已报完工；同组第 20 道没报工，按整组实际周期保留。
    outcome = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-08T00:00:00", actual_end="2026-09-10T00:00:00"))
    assert outcome["result"] == "committed", outcome
    prepared = compute_run(case.conn, case.settings("EXT", start_date="2026-09-11"), case.projections("EXT")).candidates[0].business
    assert prepared.basis_kind_by_op_id == {
        first: "execution_seed", second: "group_actual_derived", single: "planned"}


def _setup_merged_external_batch(case, batch_id="EXT_M"):
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',172800000000,'S1');
    """)
    for seq in (10, 20):
        conn.execute(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
            "VALUES ('P_EXT',?,'EXT','External','external','S1',86400000000,'G1')",
            (seq,),
        )
    conn.commit()
    with TransactionManager(conn).transaction():
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
            "VALUES (?,'P_EXT',1,'2026-09-25','yes')",
            (batch_id,),
        )
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget(batch_id, writer.prepare_templates(rows, facts=facts, groups=groups))])
    conn.commit()
    ids = [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))]
    return ids[0], ids[1]


def test_stale_baseline_candidate_adoption_reports_live_merged_external_split_without_full_preflight_tables(
    candidate_case, monkeypatch
):
    """基线已推进到 v2（异版）且现场更正导致合并外协周期分裂时，候选采用预检与提交都在 snapshot_stale 下
    附带 external_cycle_actuals_differ 冲突明细，且诊断链路不无故加载全量预检配置/物料/技能表。"""
    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_M")
    v1 = _adopt(case, "stale-split-v1", _candidate(case, "stale-split-v1", "B1", "EXT_M", start_date="2026-09-09"))
    assert v1["version"] == 1

    # 基于 v1 生成候选并拿到当时有效的 write_token，随后推进正式计划至 v2 使该候选变为异版。
    stale_cand = _candidate(case, "stale-split-cand", "B1", "EXT_M", start_date="2026-09-09")
    initial_preview = service(case.conn).preview(stale_cand)
    assert initial_preview["validation"]["can_adopt"] is True
    stale_token = initial_preview["write_context"]["write_token"]

    v2 = _adopt(case, "stale-split-v2", _candidate(case, "stale-split-v2", "B1", "EXT_M", start_date="2026-09-09"))
    assert v2["version"] == 2

    # 在 v2 上先把合并外协组两道工序按同一周期报完工，再更正第 10 道（半途未改齐）触发实时周期分裂。
    for op_id in (ext_first, ext_second):
        outcome = case.command(
            "create",
            case.task(v2["version"], op_id),
            case.external_values(1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-10T08:00:00"),
        )
        assert outcome["result"] == "committed", outcome

    report_ref, revision_ref = case.conn.execute(
        "SELECT r.report_ref, r.current_revision_ref FROM WorkbenchProductionReports r "
        "JOIN WorkbenchPlanSourceRefs psr ON psr.ref = r.operation_ref "
        "WHERE psr.active=1 AND psr.source_key=? AND r.voided=0 "
        "ORDER BY r.recorded_at DESC LIMIT 1",
        (str(ext_first),),
    ).fetchone()
    corrected = case.command(
        "correct",
        report_ref,
        {
            "original_revision_ref": revision_ref,
            "reason": "现场更正外协时间",
            "actual_start": "2026-09-09T09:00:00",
            "actual_end": "2026-09-10T09:00:00",
        },
    )
    assert corrected["result"] == "committed", corrected

    first_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(ext_first),),
    ).fetchone()[0]

    captured_tables = []
    original_capture = WorkbenchPreflightFactsRepository.capture_table

    def track_capture(repo, name):
        captured_tables.append(name)
        return original_capture(repo, name)

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", track_capture)

    adopter = service(case.conn)
    blocked_preview = adopter.preview(stale_cand)
    assert blocked_preview["validation"]["can_adopt"] is False
    issues = blocked_preview["validation"]["issues"]
    assert issues[0]["code"] == "snapshot_stale"
    assert issues[0]["message"] == "排产时的正式计划已经变了，这次没有采用，正式计划没有改动。请重新做排产检查。"
    split_issues = [item for item in issues if item["code"] == "external_cycle_actuals_differ"]
    assert len(split_issues) == 1, issues
    assert split_issues[0]["batch_id"] == "EXT_M"
    assert split_issues[0]["operation_ref"] == first_ref
    assert {"ScheduleConfig", "BatchMaterials", "OperatorSkill", "Machines"}.isdisjoint(captured_tables)

    captured_tables.clear()
    with pytest.raises(WorkbenchCommandRejected) as adopt_stale:
        adopter.adopt(stale_cand, stale_token, "stale-split-adopt-01", INTENT)
    assert adopt_stale.value.code == "snapshot_stale"
    assert adopt_stale.value.conflicts is not None
    assert [
        (item["code"], item["batch_id"], item["operation_ref"])
        for item in adopt_stale.value.conflicts
    ] == [("external_cycle_actuals_differ", "EXT_M", first_ref)]
    assert {"ScheduleConfig", "BatchMaterials", "OperatorSkill", "Machines"}.isdisjoint(captured_tables)



def test_one_snapshot_judges_each_external_context_once_for_closeout_groups_and_admission(candidate_case, monkeypatch):
    """排产受理的每份事实快照里，每道外协工序的冻结周期记录只核对一次：结案判定的合并外协分裂核对、外协组索引、
    合并外协成员构建与受理核对共用同一份结论（``PreflightFactsView.context_verdicts``）。"""
    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_M")
    judged = Counter()
    judging = []
    #: 每份结论所属的事实快照，按结论身份；连结论一起持有，身份不会被回收复用。
    snapshot_of = {}
    original_problem = external_context_module.context_problem
    original_verdict = preflight_checks.ExternalContextVerdicts.verdict
    original_context_verdicts = PreflightFactsView.__dict__["context_verdicts"]

    class SnapshotVerdicts:
        """照原样取 ``PreflightFactsView.context_verdicts``，并记下取到的结论属于哪份事实快照。"""

        def __get__(self, facts, owner):
            verdicts = original_context_verdicts.__get__(facts, owner)
            snapshot_of[id(verdicts)] = verdicts, facts
            return verdicts

    def counted_problem(row, *, operation_id, part_no, sequence):
        judged[(judging[-1] if judging else None, operation_id)] += 1
        return original_problem(row, operation_id=operation_id, part_no=part_no, sequence=sequence)

    def tracked_verdict(verdicts, op_id, *, part_no, sequence):
        judging.append(snapshot_of[id(verdicts)][1])
        try:
            return original_verdict(verdicts, op_id, part_no=part_no, sequence=sequence)
        finally:
            judging.pop()

    monkeypatch.setattr(PreflightFactsView, "context_verdicts", SnapshotVerdicts())
    monkeypatch.setattr(external_context_module, "context_problem", counted_problem)
    monkeypatch.setattr(preflight_checks, "context_problem", counted_problem)
    monkeypatch.setattr(preflight_checks.ExternalContextVerdicts, "verdict", tracked_verdict)
    accepted = case.accept(key="closeout-run-request-shared-verdicts", settings=case.settings("EXT_M"))
    assert accepted["run_ref"]
    # 按（事实快照，工序）计：同一快照里不管经过几份结论，每道外协工序的记录只核对一次。
    assert None not in {facts for facts, _op_id in judged}
    assert judged and set(judged.values()) == {1}
    assert {op_id for _facts, op_id in judged} == {ext_first, ext_second}

def test_preflight_facts_identities_load_only_ref_tables(candidate_case, monkeypatch):
    """PreflightFactsView.refs / operation_refs 按需只加载身份引用表，不触发全量预检表读取；后续读 tables 时也不重复查表。"""
    case = candidate_case
    captured_tables = []
    original_capture = WorkbenchPreflightFactsRepository.capture_table

    def track_capture(repo, name):
        captured_tables.append(name)
        return original_capture(repo, name)

    monkeypatch.setattr(WorkbenchPreflightFactsRepository, "capture_table", track_capture)

    with LivePreflightFacts.open(case.conn) as facts:
        # 与生产一样，读身份前先在同一读快照里绑定活跃闭包。
        facts.bind_scope(resolve_active_scope(case.conn, batch_refs=[case.ref("batch", "B1")]))
        assert ("batch", "B1") in facts.refs
        assert case.op_id in facts.operation_refs
        assert set(captured_tables) == {"WorkbenchEntityRefs", "WorkbenchPlanSourceRefs"}

        tables = facts.tables
        assert "ScheduleConfig" in tables
        assert captured_tables.count("WorkbenchEntityRefs") == 1
        assert captured_tables.count("WorkbenchPlanSourceRefs") == 1
