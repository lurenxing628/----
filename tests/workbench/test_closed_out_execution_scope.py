"""结案判定前置与范围外历史实占：走真实排产检查、排产、候选采用和试调公开链路。

B1 已整批完工结案、退出（或将退出）正式计划：它不再要求压成一条排程种子行，排产检查也不再拿它的报工拦路；
它在新窗口里的真实占用仍由求解器避开，候选校验、候选采用复核与试调核对都按它查重叠。
"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import admit_preflight_input
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.run import reported_execution
from core.services.workbench.run.preflight import PreflightService, evaluate_preflight
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.piece_adoption_support import split
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.run_jobs_support import RUN_NOW
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.trial_adoption_support import BASE as TRIAL_ADOPTION_BASE
from tests.workbench.trial_adoption_support import api as trial_adoption_api
from tests.workbench.trial_adoption_support import external_operation
from tests.workbench.trial_adoption_support import service as trial_adoption
from tests.workbench.trial_support import change, changed, create, read_draft, read_scenario, written_scenario
from tests.workbench.trial_support import service as trial_service
from web.routes.workbench.preflight import admit_preflight_input_token

OVERLAP_CODES = {"machine_overlap", "operator_overlap", "execution_resource_overlap"}


def _run_preview(conn, input_ref):
    return run_service(conn).preview(admit_preflight_input_token(input_ref), now=RUN_NOW)


def _run(case, key, *batches, **settings):
    accepted = case.accept(key="scope-run-request-" + key, settings=case.settings(*batches, **settings))
    return WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))


def _candidate(case, key, *batches, _role=None, **settings):
    run = _run(case, key, *batches, **settings)
    assert run["state"] == "complete", run
    if _role is not None:
        return next(row["candidate_ref"] for row in run["candidates"] if row["strategy_role"] == _role)
    return run["candidates"][0]["candidate_ref"]


def _adoptable(case, ref):
    checked = candidate_adoption(case.conn).preview(ref)
    assert checked["validation"]["can_adopt"], checked
    return checked["write_context"]["write_token"]


def _adopt(case, key, ref):
    outcome = candidate_adoption(case.conn).adopt(ref, _adoptable(case, ref), "scope-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _tasks(case, ref):
    return {task["op_id"]: (task["start_time"], task["end_time"], task["machine_id"], task["operator_id"])
            for task in CandidateStore(case.conn).tasks(ref)}


def _rows(case, version):
    return {row[0]: tuple(row[1:]) for row in case.conn.execute(
        "SELECT op_id, batch_id, start_time, end_time FROM Schedule WHERE version=? ORDER BY op_id", (version,))}


def _report(case, version, op_id, quantity, start, end, hours, machine="M1", operator="O1"):
    outcome = case.command("create", case.task(version, op_id), case.values(
        quantity, actual_start=start, actual_end=end, effective_processing_hours=hours,
        actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    assert outcome["result"] == "committed", outcome


def _external(case, version, op_id, quantity, start, end):
    """外协报工只填起止与数量。"""
    outcome = case.command("create", case.task(version, op_id), case.external_values(
        quantity, actual_start=start, actual_end=end))
    assert outcome["result"] == "committed", outcome


def _codes(validation):
    return {item["code"] for item in validation["issues"]}


def _save(case, draft, suffix):
    return written_scenario(trial_service(case.conn), trial_service(case.conn).save(draft["draft_ref"], {"name": "Closeout scope " + suffix},
                                         draft["write_context"]["write_token"], "scope-trial-save-" + suffix))


def _latest_rows(case):
    return _rows(case, case.conn.execute("SELECT MAX(version) FROM ScheduleHistory").fetchone()[0])


def test_two_shift_closed_out_batch_does_not_block_the_next_scope(candidate_case):
    case = candidate_case
    case.batch("B2")
    b2_first, b2_second = case.operation("B2", seq=1), case.operation("B2", seq=2)
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2", start_date="2026-09-09"))
    # B1 分两班报完工：09-09 08:00–09:00 报 1 件，13:00–14:00 报 2 件，中间留空。
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)
    # B2 第一道已连续报完工，试调要按它的实际固定（执行锚）；第二道还没报工。
    _report(case, v1, b2_first, 3, "2026-09-09T10:00:00", "2026-09-09T11:00:00", 1)

    # 新排产从 09-10 起：B1 已整批结案，只排 B2 的排产检查、排产受理和候选采用都不被 B1 的两段报工拦下。
    settings = case.settings("B2", start_date="2026-09-10")
    data = PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert not data.blockers, data.blockers
    preview = _run_preview(case.conn, case.preflight(settings))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    ref = _candidate(case, "v2", "B2", start_date="2026-09-10")
    _adoptable(case, ref)

    # 从这个候选发起试调：执行锚只为试调自己的工序解析，范围外已结案的 B1 不进守卫。
    draft = create(case, {"base": {"candidate_ref": ref}}, key="scope-trial-create-0001")
    assert "execution_anchor_unproven" not in _codes(draft["validation"]), draft["validation"]
    saved = _save(case, draft, "0001")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-adopt-0001", INTENT)
    assert outcome["result"] == "committed", outcome
    # 采用后 B1 退出新正式计划，只剩 B2。
    assert set(_latest_rows(case)) == {b2_first, b2_second}


def _b1_closed_out_by_v2(case):
    """B1 在 09-09 08:00–10:00 于 M1/O1 报完工，随 v2（09-10 起只排 B2）整批结案退出正式计划。"""
    case.batch("B2", due_date="2026-09-09")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2)
    v2 = _adopt(case, "v2", _candidate(case, "v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}
    return b2, v2


def test_backdated_candidate_avoids_closed_out_actual_occupancy(candidate_case):
    case = candidate_case
    b2, _v2 = _b1_closed_out_by_v2(case)
    # 回拨起日到 09-09：B1 已退出正式计划，但它 08:00–10:00 的真实占用仍在窗口里，全厂统筹避开它排到 10:00。
    ref = _candidate(case, "v3", "B2", start_date="2026-09-09", _role="global_reoptimize")
    assert _tasks(case, ref) == {b2: (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 10, 45), "M1", "O1")}
    _adoptable(case, ref)


def test_trial_moved_onto_closed_out_actual_occupancy_is_blocked(candidate_case):
    case = candidate_case
    b2, v2 = _b1_closed_out_by_v2(case)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-create-0002")
    assert not _codes(draft["validation"]) & OVERLAP_CODES, draft["validation"]
    # 前移到 09-09 08:00 起：来源排产从 09-10 起，B1 08:00–10:00 的真实占用在来源窗口之前，照样核对出重叠。
    moved = changed(case, draft, start="2026-09-09T08:00:00", machine="M1", operator="O1",
                    key="scope-trial-change-0002")
    assert (moved["tasks"][0]["start"], moved["tasks"][0]["end"]) == ("2026-09-09T08:00:00", "2026-09-09T08:45:00")
    assert "execution_resource_overlap" in _codes(moved["validation"]), moved["validation"]
    saved = _save(case, moved, "0002")
    checked = trial_adoption(case.conn).preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is False, checked
    assert "execution_resource_overlap" in str(checked["validation"]["issues"]), checked
    assert set(_latest_rows(case)) == {b2}


def test_trial_moved_before_its_source_window_into_free_time_stays_adoptable(candidate_case):
    case = candidate_case
    b2, v2 = _b1_closed_out_by_v2(case)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-create-0003")
    # 前移到 B1 实际占用之后的 09-09 10:00：没有重叠；补读的历史实占不改变草稿的准入比较基准，照常可以采用。
    moved = changed(case, draft, start="2026-09-09T10:00:00", machine="M1", operator="O1",
                    key="scope-trial-change-0003")
    assert not _codes(moved["validation"]) & OVERLAP_CODES, moved["validation"]
    saved = _save(case, moved, "0003")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-adopt-0003", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-09T10:00:00", "2026-09-09T10:45:00")}


def test_trial_moved_before_its_window_past_the_protection_bound_refuses_before_loading_ledger_details(
    candidate_case, monkeypatch
):
    """前移到来源窗口之前时，核对按最早一行补读范围外实占：补读到的工序连同建稿时读到的超过保护上限，就在那次同戳
    补读里当场 413，不读任何一道的台账明细；草稿不变。"""
    from core.services.execution.ledger_reader import ExecutionLedgerReader

    case = candidate_case
    b2, v2 = _b1_closed_out_by_v2(case)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-create-0413")
    # 建稿按来源窗口（09-10 起）读范围外报工：B1 09-09 的实占不在其中；只容 0 道时，前移后补读到的 B1 就超限。
    monkeypatch.setattr(reported_execution, "MAX_WINDOW_OPERATIONS", 0)
    late, loads = [], []
    real_read_at_stamp, real_load = LivePreflightFacts.read_at_stamp, ExecutionLedgerReader.load

    def marked_read_at_stamp(facts, reader):
        late.append(True)
        try:
            return real_read_at_stamp(facts, reader)
        finally:
            late.append(False)

    def spy_load(reader, scope, refs, **kwargs):
        loads.append((bool(late) and late[-1], list(refs)))
        return real_load(reader, scope, refs, **kwargs)

    monkeypatch.setattr(LivePreflightFacts, "read_at_stamp", marked_read_at_stamp)
    monkeypatch.setattr(ExecutionLedgerReader, "load", spy_load)
    with pytest.raises(WorkbenchCommandRejected) as refused:
        change(case, draft, start="2026-09-09T08:00:00", machine="M1", operator="O1", key="scope-trial-change-0413")
    assert (refused.value.code, refused.value.status) == ("query_too_large", 413)
    # 读事实那次照常读了台账，同戳补读进去过且一道台账明细也没读。
    assert late == [True, False], late
    assert loads and not any(inside for inside, _refs in loads), loads
    assert read_draft(case.conn, draft["draft_ref"])["revision"] == draft["revision"]


def test_two_shift_closed_out_batch_selected_into_candidate_can_be_trialed_and_adopted(candidate_case):
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2", start_date="2026-09-09"))
    # B1 分两班非连续报完工，在 09-10 起点前已整批结案；仍在 v1 里并与 B2 一起勾选生成候选。
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)

    # B1+B2 候选不再为已结案的 B1 强造排程种子，仅排 B2；转试调后同样只含 B2，但两段实占仍受保护。
    ref = _candidate(case, "v2-both", "B1", "B2", start_date="2026-09-10")
    assert set(_tasks(case, ref)) == {b2}
    _adoptable(case, ref)
    draft = create(case, {"base": {"candidate_ref": ref}}, key="scope-trial-create-both")
    assert "execution_anchor_unproven" not in _codes(draft["validation"]), draft["validation"]
    assert not _codes(draft["validation"]) & OVERLAP_CODES, draft["validation"]
    assert [task["operation_ref"] for task in draft["tasks"]] == [operation_ref(case, b2)]

    # 中间空档 09:00-13:00 可排；压到两段实际占用（08:00-09:00 或 13:00-14:00）均报重叠。
    gap = changed(case, draft, start="2026-09-09T09:00:00", machine="M1", operator="O1",
                  key="scope-trial-change-gap")
    assert not _codes(gap["validation"]) & OVERLAP_CODES, gap["validation"]
    hit_first = changed(case, gap, start="2026-09-09T08:00:00", machine="M1", operator="O1",
                        key="scope-trial-change-first")
    assert "execution_resource_overlap" in _codes(hit_first["validation"]), hit_first["validation"]
    hit_second = changed(case, hit_first, start="2026-09-09T13:00:00", machine="M1", operator="O1",
                         key="scope-trial-change-second")
    assert "execution_resource_overlap" in _codes(hit_second["validation"]), hit_second["validation"]

    # 调整回空档后保存并正式采用成功，新正式计划剔除已结案的 B1 只留 B2。
    valid = changed(case, hit_second, start="2026-09-09T10:00:00", machine="M1", operator="O1",
                    key="scope-trial-change-valid")
    assert not _codes(valid["validation"]) & OVERLAP_CODES, valid["validation"]
    saved = _save(case, valid, "both")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-adopt-both", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-09T10:00:00", "2026-09-09T10:45:00")}


def test_official_plan_trial_keeps_completed_actuals_anchor_for_two_shift_closed_out_batch(candidate_case):
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    # v1 起点 09-10 含 B1 和 B2；B1 在 09-09 分两班提前报齐结案（<= 09-10T00:00:00）。
    v1 = _adopt(case, "plan-v1", _candidate(case, "plan-v1", "B1", "B2", start_date="2026-09-10"))
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="scope-trial-create-plan-v1")
    assert "execution_anchor_unproven" not in _codes(draft["validation"]), draft["validation"]
    assert not _codes(draft["validation"]) & OVERLAP_CODES, draft["validation"]
    refs = [task["operation_ref"] for task in draft["tasks"]]
    b1_task = draft["tasks"][refs.index(operation_ref(case, case.op_id))]
    assert b1_task["execution_anchor"]["basis"] == "completed_actuals"
    assert (b1_task["start"], b1_task["end"]) == ("2026-09-09T08:00:00", "2026-09-09T14:00:00")
    b2_index = refs.index(operation_ref(case, b2))

    # 移入两班空档 09:00-13:00 通过，压两班实占报重叠，采用时已结案的 B1 整批退出。
    gap = changed(case, draft, start="2026-09-09T10:00:00", machine="M1", operator="O1", task=b2_index,
                  key="scope-trial-plan-gap")
    assert not _codes(gap["validation"]) & OVERLAP_CODES, gap["validation"]
    hit = changed(case, gap, start="2026-09-09T13:00:00", machine="M1", operator="O1", task=b2_index,
                  key="scope-trial-plan-hit")
    assert "execution_resource_overlap" in _codes(hit["validation"]), hit["validation"]
    valid = changed(case, hit, start="2026-09-09T10:00:00", machine="M1", operator="O1", task=b2_index,
                    key="scope-trial-plan-valid")
    saved = _save(case, valid, "plan-v1")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-adopt-plan-v1", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-09T10:00:00", "2026-09-09T10:45:00")}


def test_zero_duration_partial_report_on_positive_work_consistent_across_candidate_trial_and_adoption(candidate_case):
    case = candidate_case
    case.batch("B2")
    b2_first, b2_second = case.operation("B2", seq=1), case.operation("B2", seq=2)
    case.conn.commit()
    v1 = _adopt(case, "z-v1", _candidate(case, "z-v1", "B1", "B2", start_date="2026-09-09"))
    # B1 正定额工序先登记 08:00-08:00（有效工时 0）分次报工，再在 09:00-10:00 报完结案。
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T08:00:00", 0)
    _report(case, v1, case.op_id, 2, "2026-09-09T09:00:00", "2026-09-09T10:00:00", 1)
    # B2 第一道已完工（历史开工 08:30，用作试调中的 completed_actuals 锚，不应把范围外保护起点拉早到 08:30）。
    _report(case, v1, b2_first, 3, "2026-09-09T08:30:00", "2026-09-09T09:00:00", 0.5)

    # 1. 次日重排候选并采用：B1 在 09-10 前已结案退出，候选生成与采用均通过。
    v2 = _adopt(case, "z-v2", _candidate(case, "z-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2_first, b2_second}

    # 2. 次日重排试调采用：completed_actuals 锚行不拉早 occupancy_since，08:00 的零时长报工不报 interval_unknown。
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-zero-next-day")
    assert "execution_resource_interval_unknown" not in _codes(draft["validation"]), draft["validation"]

    # 3. 试调将 B2 第二道前移到当天 10:00（晚于 08:00 零时长段与 09:00-10:00 占用段）：试调核对、保存与正式采用一致通过。
    refs = [task["operation_ref"] for task in draft["tasks"]]
    second = refs.index(operation_ref(case, b2_second))
    moved = changed(case, draft, start="2026-09-09T10:00:00", machine="M1", operator="O1", task=second,
                    key="scope-trial-zero-moved")
    assert "execution_resource_interval_unknown" not in _codes(moved["validation"]), moved["validation"]
    assert not _codes(moved["validation"]) & OVERLAP_CODES, moved["validation"]
    saved = _save(case, moved, "zero-moved")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-zero-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case)[b2_second] == ("B2", "2026-09-09T10:00:00", "2026-09-09T10:45:00")


def test_external_reports_over_protection_window_do_not_trigger_413(candidate_case, monkeypatch):
    case = candidate_case
    # 构造 4 道外协工序（B1 的第 2 道与 EXT1..3）并报完工退出（超过收窄后的 MAX_WINDOW_OPERATIONS=2），验证排产与试调均不误报 413。
    ext_ops = [external_operation(case)]
    for index in range(1, 4):
        batch = f"EXT{index}"
        case.batch(batch)
        ext_ops.append(case.operation(
            batch, seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external",
            supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US,
        ))
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "ext-v1", _candidate(case, "ext-v1", "B1", "B2", "EXT1", "EXT2", "EXT3", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T08:45:00", 0.75)
    for op_id in ext_ops:
        _external(case, v1, op_id, 3, "2026-09-09T09:00:00", "2026-09-10T09:00:00")
    v2 = _adopt(case, "ext-v2", _candidate(case, "ext-v2", "B2", start_date="2026-09-11"))
    assert set(_rows(case, v2)) == {b2}

    monkeypatch.setattr(reported_execution, "MAX_WINDOW_OPERATIONS", 2)
    # 回拨到 09-09：4 道范围外外协报工的 actual_end > 09-09T00:00:00，但不占本厂资源也不计入上限（自制仅 B1 1 道）。
    preview = _run_preview(case.conn, case.preflight(case.settings("B2", start_date="2026-09-09")))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    ref = _candidate(case, "ext-v3", "B2", start_date="2026-09-09")
    _adoptable(case, ref)

    # 试调创建与前移触发范围外实占的同戳补读（occupancy_context）也不触发 413。
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-ext-cap")
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]
    moved = changed(case, draft, start="2026-09-09T09:00:00", machine="M1", operator="O1",
                    key="scope-trial-ext-move")
    assert not _codes(moved["validation"]) & OVERLAP_CODES, moved["validation"]


def test_run_and_trial_use_covered_index_without_full_report_table_scan(candidate_case, monkeypatch):
    case = candidate_case
    b2, v2 = _b1_closed_out_by_v2(case)

    # 1. 验证仓储下推查询真实执行的 SQL 两条 UNION 分支都命中 idx_wb_exec_reports_active_end 覆盖索引。
    b2_ref = operation_ref(case, b2)
    repo_sql = []
    case.conn.set_trace_callback(repo_sql.append)
    try:
        found = WorkbenchExecutionRepository(case.conn).internal_operations_reported_since(
            "2026-09-09T00:00:00", exclude_refs=[b2_ref], limit=10
        )
    finally:
        case.conn.set_trace_callback(None)
    assert found == [operation_ref(case, case.op_id)]
    plan_rows = case.conn.execute("EXPLAIN QUERY PLAN " + repo_sql[0]).fetchall()
    details = [row[3] for row in plan_rows]
    assert sum("idx_wb_exec_reports_active_end" in text for text in details) == 2, details

    # 2. 排产预览不被已结案的报工阻断；生成候选后按 V2 建的试调草稿校验通过。
    preview = _run_preview(case.conn, case.preflight(case.settings("B2", start_date="2026-09-10")))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    _candidate(case, "trace-v3", "B2", start_date="2026-09-10")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-trace")
    assert draft["validation"]["constraints_status"] == "valid", draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]

    # 3. 试调核对的范围外补读：各行都不早于来源窗口起点（09-10）时只有读事实那次按窗口起点读一回，不补读；前移到窗口
    #    之前时，第二阶段在读事实那次的写入标记上另开短读事务按最早一行补读一次；补读前库被推进就锁外重读一轮，照常改成。
    window_start, reads = "2026-09-10T00:00:00", []
    real_since = WorkbenchExecutionRepository.internal_operations_reported_since

    def spy_since(repo, since, **kwargs):
        reads.append((since, repo.conn.in_transaction))
        return real_since(repo, since, **kwargs)

    monkeypatch.setattr(WorkbenchExecutionRepository, "internal_operations_reported_since", spy_since)
    in_window = change(case, draft, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="scope-trial-in-window")
    assert in_window["result"] == "committed", in_window
    assert reads == [(window_start, True)], reads

    current = read_draft(case.conn, draft["draft_ref"])
    reads.clear()
    late_reads = []
    real_read_at_stamp = LivePreflightFacts.read_at_stamp
    writer = open_test_connection(case.path, timeout=0.2)
    writer.execute("PRAGMA busy_timeout=200")

    def drift_before_first_late_read(facts, reader):
        late_reads.append(facts.conn.in_transaction)
        if len(late_reads) == 1:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO OperationLogs(log_level, module, action) VALUES ('INFO', 'test', 'unrelated-drift')")
            writer.commit()
        return real_read_at_stamp(facts, reader)

    monkeypatch.setattr(LivePreflightFacts, "read_at_stamp", drift_before_first_late_read)
    try:
        backdated = change(case, current, start="2026-09-09T11:00:00", machine="M1", operator="O1",
                           key="scope-trial-backdated")
    finally:
        writer.close()
    assert backdated["result"] == "committed" and backdated["data"]["revision"] == current["revision"] + 1, backdated
    assert late_reads and not any(late_reads), late_reads
    assert reads == [(window_start, True), (window_start, True), ("2026-09-09T11:00:00", True)], reads
    assert set(_rows(case, v2)) == {b2}


def test_outside_actual_occupancy_drives_auto_assign_and_candidate_changeover_count(candidate_case):
    case = candidate_case
    # M1 刚做完 T1（B1 已结案退出），M2 刚做完 T2（B2 已结案退出）；两台均可做 T1/T2，10:00 同时空闲。
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2'),('M2','T1'),('M2','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2'),('O2','T1'),('O2','T2');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2'),('O2','M1'),('O2','M2');
    """)
    case.batch("B2")
    case.batch("B3", due_date="2026-09-09")
    case.batch("B4")
    b2 = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M2", operator_id="O2")
    b3 = case.operation("B3", op_type_id="T2", op_type_name="Milling", machine_id=None, operator_id=None)
    b4 = case.operation("B4", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1")
    case.conn.commit()
    case.config(auto_assign_enabled="yes")

    v1 = _adopt(case, "chg-v1", _candidate(case, "chg-v1", "B1", "B2", "B3", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2, machine="M1", operator="O1")
    _report(case, v1, b2, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2, machine="M2", operator="O2")
    v2 = _adopt(case, "chg-v2", _candidate(case, "chg-v2", "B3", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b3}

    # 1. 自动选机回拨到 09-09：M1 上一道是 T1，M2 上一道是 T2，两台在 10:00 均可排 T2，全厂统筹自动选 M2 且换型为 0。
    auto_run = _run(case, "chg-auto", "B3", start_date="2026-09-09")
    assert auto_run["state"] == "complete", auto_run
    auto_ref = next(row["candidate_ref"] for row in auto_run["candidates"] if row["strategy_role"] == "global_reoptimize")
    assert _tasks(case, auto_ref)[b3][2] == "M2"
    assert CandidateStore(case.conn).candidate(auto_ref)["artifact"]["metrics"]["changeover_count"] == 0

    # 2. B4 创建时即固定在 M1 从已结案 T1 接续 T2（B3 仍自动选 M2 零换型）：候选 changeover_count 准确计入 1 次换型。
    fixed_run = _run(case, "chg-fixed", "B3", "B4", start_date="2026-09-09")
    assert fixed_run["state"] == "complete", fixed_run
    fixed_ref = next(row["candidate_ref"] for row in fixed_run["candidates"] if row["strategy_role"] == "global_reoptimize")
    assert _tasks(case, fixed_ref)[b4][2] == "M1"
    assert CandidateStore(case.conn).candidate(fixed_ref)["artifact"]["metrics"]["changeover_count"] == 1


def _one_operator_on_three_machines(case):
    """O1 一人看三台设备：B1 在 M1、B3 在 M2、B2 第一道在 M3 的实际时段两两重叠，报工侧不拦。
    v2 从 09-10 起只排 B2：B1、B3 整批结案退出，B2 第一道按实际沿用成执行种子。"""
    for machine in ("M2", "M3"):
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, "Lathe " + machine))
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine,))
        case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1',?)", (machine,))
    case.batch("B2", due_date="2026-09-09")
    case.batch("B3")
    b2_first = case.operation("B2", seq=1, machine_id="M3")
    b2_second = case.operation("B2", seq=2)
    b3 = case.operation("B3", machine_id="M2")
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2", "B3", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2)
    _report(case, v1, b3, 3, "2026-09-09T09:30:00", "2026-09-09T11:00:00", 1.5, machine="M2")
    _report(case, v1, b2_first, 3, "2026-09-09T09:00:00", "2026-09-09T10:30:00", 1.5, machine="M3")
    v2 = _adopt(case, "v2", _candidate(case, "v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2_first, b2_second}
    return b2_first, b2_second


def test_overlapping_actuals_on_one_operator_block_only_new_arrangements(candidate_case):
    case = candidate_case
    _b2_first, b2_second = _one_operator_on_three_machines(case)

    # 回拨起日到 09-09：B1、B3 是范围外实占，B2 第一道是执行种子，三段彼此重叠都不算候选重叠；
    # 新排的 B2 第二道避开 O1 三段的并集（08:00–11:00），候选照常生成并可以采用。
    ref = _candidate(case, "v3", "B2", start_date="2026-09-09", _role="global_reoptimize")
    assert _tasks(case, ref)[b2_second] == (datetime(2026, 9, 9, 11), datetime(2026, 9, 9, 11, 45), "M1", "O1")
    _adoptable(case, ref)


def _backdated_plan_trial(case, suffix):
    """回拨到 09-09 的候选采用成新正式计划，从它发起试调：B2 第一道是按实际固定的已完工行。"""
    version = _adopt(case, "v3-" + suffix, _candidate(case, "v3-" + suffix, "B2", start_date="2026-09-09"))
    return create(case, {"base": {"plan_ref": case.plan_ref(version)}}, key="scope-trial-create-" + suffix)


def test_trial_over_overlapping_actuals_reports_no_overlap_and_adopts(candidate_case):
    case = candidate_case
    b2_first, b2_second = _one_operator_on_three_machines(case)
    draft = _backdated_plan_trial(case, "0004")
    anchored = next(task for task in draft["tasks"] if task["operation_ref"] == operation_ref(case, b2_first))
    assert anchored["execution_anchor"]["basis"] == "completed_actuals"
    # 已完工试调行与范围外 B1、B3 的实际段彼此重叠，都是历史实占，试调不报重叠。
    assert not _codes(draft["validation"]) & OVERLAP_CODES, draft["validation"]
    saved = _save(case, draft, "0004")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-adopt-0004", INTENT)
    assert outcome["result"] == "committed", outcome
    assert set(_latest_rows(case)) == {b2_first, b2_second}


def test_trial_row_moved_onto_a_completed_trial_row_reports_both_overlaps(candidate_case):
    case = candidate_case
    b2_first, b2_second = _one_operator_on_three_machines(case)
    draft = _backdated_plan_trial(case, "0005")
    refs = [task["operation_ref"] for task in draft["tasks"]]
    second = refs.index(operation_ref(case, b2_second))
    # 把 B2 第二道挪到 M3/O1 的 09:30：压在已完工的 B2 第一道 09:00–10:30 的实际段上（M3 只有它占用）。
    moved = changed(case, draft, start="2026-09-09T09:30:00", machine="M3", operator="O1", task=second,
                    key="scope-trial-change-0005")
    task_ref, completed_ref = moved["tasks"][second]["task_ref"], moved["tasks"][refs.index(operation_ref(case, b2_first))]["task_ref"]
    found = {(item["code"], item["task_ref"], item.get("related_task_ref")) for item in moved["validation"]["issues"]
             if item["code"] in OVERLAP_CODES}
    assert ("execution_resource_overlap", task_ref, None) in found, found
    assert {code for code, *_ in found} == OVERLAP_CODES, found
    machine = {item for item in found if item[0] == "machine_overlap"}
    assert machine and all({task_ref, completed_ref} == {ref for ref in item[1:] if ref} for item in machine), found


def test_trial_on_other_machine_backdated_past_m1_zero_duration_partial_report_adopts(candidate_case):
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopt(case, "m1-zero-v1", _candidate(case, "m1-zero-v1", "B1", "B2", start_date="2026-09-09"))
    # M1 上的 B1 先登记 09:00-09:00 零时长分次报工，再在 10:00-11:00 报完结案退出。
    _report(case, v1, case.op_id, 1, "2026-09-09T09:00:00", "2026-09-09T09:00:00", 0)
    _report(case, v1, case.op_id, 2, "2026-09-09T10:00:00", "2026-09-09T11:00:00", 1)
    v2 = _adopt(case, "m1-zero-v2", _candidate(case, "m1-zero-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    # M2 上的 B2 回拨试调到 09-09 08:00（早于 M1 的 09:00 零时长报工）：不占用 M1/O1，编辑、保存与采用均通过。
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="scope-trial-m2-backdate")
    moved = changed(case, draft, start="2026-09-09T08:00:00", machine="M2", operator="O2",
                    key="scope-trial-m2-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = _save(case, moved, "m2-backdate")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-m2-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-09T08:00:00", "2026-09-09T08:45:00")}


def test_positive_work_closed_out_with_single_zero_duration_report_succeeds_next_day(candidate_case):
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "single-zero-v1", _candidate(case, "single-zero-v1", "B1", "B2", start_date="2026-09-09"))
    # 正定额工序 B1 在 09-09 以零时长一次报齐结案。
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T08:00:00", 0)

    # 次日 B1+B2 同选：预检、受理预览、候选生成与采用均通过，B1 不强造正式排程种子，采用后只留 B2。
    settings = case.settings("B1", "B2", start_date="2026-09-10")
    data = PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert not data.blockers, data.blockers
    preview = _run_preview(case.conn, case.preflight(settings))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    ref = _candidate(case, "single-zero-v2", "B1", "B2", start_date="2026-09-10")
    assert set(_tasks(case, ref)) == {b2}
    v2 = _adopt(case, "single-zero-v2", ref)
    assert set(_rows(case, v2)) == {b2}


def closed_out_batch_beside_merged_external_group(case):
    """B1 分两班报完在 09-10 前结案；EXT 合并外协组第 10 道已报完、第 20 道未报工；B2 待排。返回 EXT 的两道工序。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',172800000000,'S1');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id)
        VALUES ('P_EXT',10,'EXT','External','external','S1',86400000000,'G1'),
               ('P_EXT',20,'EXT','External','external','S1',86400000000,'G1');
    """)
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        part_ops = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(part_ops, facts=facts, groups=groups))])
    ext_first, ext_second = [
        row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")
    ]
    case.batch("B2")
    case.operation("B2")
    conn.commit()

    v1 = _adopt(case, "ext-grp-v1", _candidate(case, "ext-grp-v1", "B1", "EXT", "B2", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)
    _external(case, v1, ext_first, 1, "2026-09-09T09:00:00", "2026-09-10T09:00:00")
    return ext_first, ext_second


def test_preflight_and_admission_with_two_shift_closed_out_batch_and_merged_external_group(candidate_case):
    case = candidate_case
    conn = case.conn
    _, ext_second = closed_out_batch_beside_merged_external_group(case)

    # 三批同选（B1 + EXT + B2）：合并外协预检不把无关已结案的 B1 送进守卫，预检与受理预览均通过。
    settings = case.settings("B1", "EXT", "B2", start_date="2026-09-10")
    data = project_preflight_public_data(PreflightService(conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ))
    assert data["blockers"] == [], data["blockers"]
    by_ref = {row["operation_ref"]: row for row in data["tasks"]}
    ext_second_row = by_ref[operation_ref(case, ext_second)]
    assert ext_second_row["status"] == "protected"
    assert [item["code"] for item in ext_second_row["issues"]] == ["external_group_actuals_preserved"]
    preview = _run_preview(conn, case.preflight(settings))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]


def test_trial_create_and_adopt_with_two_outside_reported_ops_at_window_limit(candidate_case, monkeypatch):
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2")
    b3 = case.operation("B3", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopt(case, "lim-v1", _candidate(case, "lim-v1", "B1", "B2", "B3", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1, machine="M1", operator="O1")
    _report(case, v1, b3, 3, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1, machine="M2", operator="O2")
    v2 = _adopt(case, "lim-v2", _candidate(case, "lim-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    # MAX_WINDOW_OPERATIONS=2 下 2 道范围外报工（B1、B3）+ 1 道待排工序（B2）：候选与转试调创建、采用口径统一且通过。
    monkeypatch.setattr(reported_execution, "MAX_WINDOW_OPERATIONS", 2)
    ref = _candidate(case, "lim-v3", "B2", start_date="2026-09-09")
    _adoptable(case, ref)
    draft = create(case, {"base": {"candidate_ref": ref}}, key="scope-trial-limit-2")
    assert draft["validation"]["issues"] == [], draft["validation"]
    saved = _save(case, draft, "limit-2")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "scope-trial-limit-2-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert set(_latest_rows(case)) == {b2}


def test_outside_reported_ops_over_single_read_cap_pass_preflight_admission_and_solve(candidate_case, monkeypatch):
    from core.services.execution import ledger_reader

    case = candidate_case
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2")
    b3 = case.operation("B3")
    case.conn.commit()
    v1 = _adopt(case, "cap-v1", _candidate(case, "cap-v1", "B1", "B2", "B3", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, b3, 3, "2026-09-09T09:00:00", "2026-09-09T10:00:00", 1)
    v2 = _adopt(case, "cap-v2", _candidate(case, "cap-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    # 单次台账读取上限压到 1：2 道范围外完工报工（B1、B3）按分片读入，保护窗口内的预检、受理、求解都不报 413。
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 1)
    preview = _run_preview(case.conn, case.preflight(case.settings("B2", start_date="2026-09-09")))
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    ref = _candidate(case, "cap-v3", "B2", start_date="2026-09-09")
    start, end, _, _ = _tasks(case, ref)[b2]
    assert start >= datetime(2026, 9, 9, 10), (start, end)
    _adoptable(case, ref)


def test_piece_batch_with_closed_out_batch_publishes_and_adopts(candidate_case):
    """R4 MAJOR 1：分件活跃批次与同选已结案批次一起生成候选并正式采用，分件校验扣减已结案工序。"""
    case = candidate_case
    piece_ops = split(case)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "piece-v1", _candidate(case, "piece-v1", "B1", "B2", start_date="2026-09-09"))
    _report(case, v1, b2, 3, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)

    # 次日同选 B1（分件活跃）与 B2（已结案）：生成候选与正式采用均通过，新正式计划保留分件全部工序、剔除 B2。
    ref = _candidate(case, "piece-v2", "B1", "B2", start_date="2026-09-10")
    assert set(_tasks(case, ref)) == set(piece_ops.values())
    v2 = _adopt(case, "piece-v2", ref)
    assert set(_rows(case, v2)) == set(piece_ops.values())


def test_official_trial_of_piece_batch_beside_closed_out_batch_adopts_over_http(candidate_case):
    """正式计划 v1 排了 B1 与分件批次 B2（共同第 10 道、两件各一道第 20 道、共同第 30 道）；B1 之后报齐完工整批结案。
    从 v1 建稿、保存，经公开接口采用预检与正式采用都通过：试调核对的行含 B1 的实绩行，采用只对参与的 B2，分件前后
    关系按 B2 的范围建，新正式计划只写 B2 的四道工序。"""
    case = candidate_case
    case.batch("B2", quantity=2)
    b2_ops = {case.operation("B2", seq=10), case.operation("B2", seq=30)}
    b2_ops |= {case.operation("B2", seq=20, piece_id=piece, op_code="B2-" + piece) for piece in ("item-A", "item-B")}
    case.conn.commit()
    v1 = _adopt(case, "piece-trial-v1", _candidate(case, "piece-trial-v1", "B1", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v1)) == b2_ops | {case.op_id}
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T08:45:00", 0.75)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="piece-trial-create")
    assert draft["validation"]["issues"] == [], draft["validation"]
    b1_task = next(task for task in draft["tasks"] if task["operation_ref"] == operation_ref(case, case.op_id))
    assert b1_task["execution_anchor"]["basis"] == "completed_actuals"
    saved = _save(case, draft, "piece-trial")

    client = trial_adoption_api(case)
    path = TRIAL_ADOPTION_BASE + saved["scenario_ref"]
    checked = client.post(path + "/adopt-preview", json={})
    assert checked.status_code == 200, checked.get_data(as_text=True)
    preview = checked.get_json()["data"]
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopted = client.post(path + "/adopt", json={"write_token": preview["write_context"]["write_token"],
                                                 "request_key": "piece-trial-adopt-0001", "input": INTENT})
    assert adopted.status_code == 200, adopted.get_data(as_text=True)
    assert adopted.get_json()["result"] == "committed", adopted.get_json()
    assert set(_latest_rows(case)) == b2_ops


def test_zero_duration_closed_out_display_anchor_occupancy_delivery_and_capacity(candidate_case):
    """R4 MAJOR 2 & 3：正定额零时长报齐结案的展示锚不占资源、不误拦、不虚增容量，交付按确认完工准时计算。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    b3 = case.operation("B3", machine_id="M1", operator_id="O1")
    case.conn.commit()
    v1 = _adopt(case, "zd-anchor-v1", _candidate(case, "zd-anchor-v1", "B1", "B2", "B3", start_date="2026-09-10"))
    # B1、B3 均在 M1/O1 上于 09-09 以正定额零时长报齐结案（早于 v1 起日 09-10 且早于 B1 交期 09-09 截止）。
    _report(case, v1, case.op_id, 3, "2026-09-09T10:00:00", "2026-09-09T10:00:00", 0)
    _report(case, v1, b3, 3, "2026-09-09T10:30:00", "2026-09-09T10:30:00", 0)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="zd-anchor-trial-create")
    assert "execution_resource_interval_unknown" not in _codes(draft["validation"]), draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]

    by_op = {task["operation_ref"]: task for task in draft["tasks"]}
    b1_task = by_op[operation_ref(case, case.op_id)]
    assert b1_task["execution_anchor"]["basis"] == "completed_actuals"
    assert "arrangement_basis" not in b1_task["execution_anchor"]
    assert "confirmed_finish" not in b1_task["execution_anchor"]
    assert (b1_task["start"], b1_task["end"]) == ("2026-09-09T10:00:00", "2026-09-09T10:00:00")
    assert b1_task["machine_ref"] == case.ref("machine", "M1")
    assert b1_task["operator_ref"] == case.ref("operator", "O1")
    assert b1_task["execution_anchor"]["message"] == "已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。"

    # 交付对比：before 保留 v1 原计划安排（planned），after 按报工确认完工 2026-09-09T10:00:00 计为 closed_out_actual 按期，跨源差值为 None。
    b1_delivery = next(row for row in draft["impacts"] if row["batch_id"] == "B1")
    assert b1_delivery["new_finish_at"] == "2026-09-09T10:00:00"
    assert b1_delivery["old_finish_at"] == "2026-09-10T08:45:00"
    assert b1_delivery["after"]["delay_hours"] == 0.0
    assert b1_delivery["after"]["risk"] == "on_time"
    assert b1_delivery["before"]["delivery_source"] == "planned"
    assert b1_delivery["after"]["delivery_source"] == "closed_out_actual"
    assert b1_delivery["before"]["scheduled_operation_count"] == 1
    assert b1_delivery["after"]["scheduled_operation_count"] == 0
    assert b1_delivery["after"]["completion_state"] == "complete"
    assert b1_delivery["shift_hours"] is None
    assert b1_delivery["delay_delta_hours"] is None
    assert b1_delivery["change_kinds"] == ["unknown"]

    # 资源负荷：M1 不被展示锚多算占用工时。
    m1_ref = case.ref("machine", "M1")
    m1_cap = next((row for row in draft["capacity"]["resources"] if row["resource_ref"] == m1_ref), None)
    assert m1_cap is None or m1_cap["occupied_hours"] == 0

    # 在 M2/O2 移动 B2 后保存并正式采用成功，B1/B3 整批退出新正式计划，只留 B2。
    b2_idx = next(i for i, task in enumerate(draft["tasks"]) if task["operation_ref"] == operation_ref(case, b2))
    moved = changed(case, draft, start="2026-09-10T10:00:00", machine="M2", operator="O2", task=b2_idx,
                    key="zd-anchor-trial-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = _save(case, moved, "zd-anchor")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "zd-anchor-trial-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-10T10:00:00", "2026-09-10T10:45:00")}


def test_old_candidate_containing_exited_batch_can_be_trialed_and_adopted(candidate_case):
    """R4 MAJOR 4：旧候选含 B1+B2 -> B1 结案退出 v2 -> 基于旧候选创建试调保存并正式采用，B1 不回流。"""
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "old-cand-v1", _candidate(case, "old-cand-v1", "B1", "B2", start_date="2026-09-09"))
    # 在 B1 尚未退出时生成一份包含 B1+B2 的旧候选（窗口起点 09-09）。
    old_candidate_ref = _candidate(case, "old-cand-base", "B1", "B2", start_date="2026-09-09")

    # B1 分两班报齐完工并随 v2（09-10 起只排 B2）合法结案退出正式计划。
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)
    v2 = _adopt(case, "old-cand-v2", _candidate(case, "old-cand-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    # 从旧候选创建试调：已退出 v2 的 B1 识别为已结案退出锚，不因不在 v2 而报 execution_scope_missing。
    draft = create(case, {"base": {"candidate_ref": old_candidate_ref}}, key="old-cand-trial-create")
    assert "execution_anchor_unproven" not in _codes(draft["validation"]), draft["validation"]
    b2_idx = next(i for i, task in enumerate(draft["tasks"]) if task["operation_ref"] == operation_ref(case, b2))
    moved = changed(case, draft, start="2026-09-10T09:00:00", machine="M1", operator="O1", task=b2_idx,
                    key="old-cand-trial-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = _save(case, moved, "old-cand")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "old-cand-trial-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-10T09:00:00", "2026-09-10T09:45:00")}


def test_preflight_external_cycles_excludes_separate_external_operations(candidate_case):
    """R4 MINOR 1：合并外协预检排除 separate 独立外协，不把两段报齐的独立外协误送进合并组守卫。"""
    case = candidate_case
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_M','Merged External','yes'), ('P_S','Separate External','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('GM','P_M',10,20,'merged',172800000000,'S1'), ('GS','P_S',10,10,'separate',NULL,'S1');
        INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id)
        VALUES ('P_M',10,'EXT','External','external','S1',86400000000,'GM'),
               ('P_M',20,'EXT','External','external','S1',86400000000,'GM'),
               ('P_S',10,'EXT','External','external','S1',86400000000,'GS');
    """)
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT_M','P_M',2,'2026-09-25','yes'), ('EXT_S','P_S',2,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        for batch_id, part_no in (("EXT_M", "P_M"), ("EXT_S", "P_S")):
            part_ops = [row for row in facts["PartOperations"] if row["part_no"] == part_no and row["status"] == "active"]
            groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == part_no}
            writer.copy_prepared_templates([TemplateCopyTarget(batch_id, writer.prepare_templates(part_ops, facts=facts, groups=groups))])
    m10, m20 = [
        row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT_M' ORDER BY seq")
    ]
    (s10,) = [
        row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT_S' ORDER BY seq")
    ]
    conn.commit()

    v1 = _adopt(case, "sep-v1", _candidate(case, "sep-v1", "EXT_M", "EXT_S", start_date="2026-09-09"))
    # 合并组第 10 道连续报齐；独立外协 EXT_S 分两段、中间留空报齐，起止与合并组不同。
    _external(case, v1, m10, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _external(case, v1, s10, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    _external(case, v1, s10, 1, "2026-09-09T13:00:00", "2026-09-09T14:00:00")

    # 同选 EXT_M + EXT_S 且 start_date=09-09（EXT_S 未结案）：合并外协预检排除 separate 组，成功推导出 m20 周期。
    data = project_preflight_public_data(PreflightService(conn).evaluate_input(
        case.settings("EXT_M", "EXT_S", start_date="2026-09-09"),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))
    by_ref = {row["operation_ref"]: row for row in data["tasks"]}
    assert by_ref[operation_ref(case, m20)]["status"] == "protected"
    assert [item["code"] for item in by_ref[operation_ref(case, m20)]["issues"]] == ["external_group_actuals_preserved"]
    # 推导出的固定周期在内部评估行（受理据此归档工序处置）里按存储形状记下同组实际起止。
    run_input = admit_preflight_input(case.settings("EXT_M", "EXT_S", start_date="2026-09-09"))
    with LivePreflightFacts.open(conn) as facts:
        loaded = PreflightService(conn).load(run_input, facts=facts)
    prepared = evaluate_preflight(loaded, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12))
    (derived,) = [row for row in prepared.evaluation_rows if row["op_id"] == m20]
    assert derived["external_execution_cycle"] == {"start": "2026-09-09T08:00:00", "end": "2026-09-10T08:00:00"}


def test_pure_historical_outside_changeover_excluded_from_candidate_changeover_count(candidate_case):
    """R4 MINOR 5：M1 上两段纯历史范围外实占之间的换型不计入仅排 M2 候选的 changeover_count。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2'),('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1")
    b3 = case.operation("B3", op_type_id="T1", op_type_name="Turning", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopt(case, "hist-chg-v1", _candidate(case, "hist-chg-v1", "B1", "B2", "B3", start_date="2026-09-09"))
    # M1 上历史实占先做 B1(T1) 再做 B2(T2) 并结案退出 v2。
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1, machine="M1", operator="O1")
    _report(case, v1, b2, 3, "2026-09-09T09:00:00", "2026-09-09T10:00:00", 1, machine="M1", operator="O1")
    v2 = _adopt(case, "hist-chg-v2", _candidate(case, "hist-chg-v2", "B3", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b3}

    # 回拨到 09-09 仅排 M2 上的 B3：M1 上 B1(T1)->B2(T2) 两段纯历史切换不计入本次候选 changeover_count。
    run = _run(case, "hist-chg-v3", "B3", start_date="2026-09-09")
    assert run["state"] == "complete", run
    ref = run["candidates"][0]["candidate_ref"]
    assert CandidateStore(case.conn).candidate(ref)["artifact"]["metrics"]["changeover_count"] == 0


def test_preview_scans_outside_report_index_once_and_adoption_restores_the_admitted_scope(candidate_case, monkeypatch):
    """排产预览（预检与受理准备）只查 1 次 internal_operations_reported_since；候选采用复核在全部预检来源修订
    仍匹配时直接恢复受理归档的执行投影，不再查报工台账。"""
    case = candidate_case
    _b2, _v2 = _b1_closed_out_by_v2(case)
    calls = []
    real = WorkbenchExecutionRepository.internal_operations_reported_since

    def tracked(self, *args, **kwargs):
        calls.append(args)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(WorkbenchExecutionRepository, "internal_operations_reported_since", tracked)

    settings = case.settings("B2", start_date="2026-09-09")
    input_ref = case.preflight(settings)
    calls.clear()
    preview = _run_preview(case.conn, input_ref)
    assert preview["write_context"]["blocked_reasons"] == [], preview["write_context"]
    assert len(calls) == 1, calls

    ref = _candidate(case, "once-v3", "B2", start_date="2026-09-09")
    calls.clear()
    checked = candidate_adoption(case.conn).preview(ref)
    assert checked["validation"]["can_adopt"], checked
    assert calls == []


def test_zero_duration_closed_out_predecessor_uses_actual_finish_without_precedence_or_changeover_conflicts(
    candidate_case,
):
    """R5 MAJOR 1 + MINOR 1：前序 09-09 零时长报齐（原计划在 09-10）、后序 09-09 完工，试调零前后序违例；
    零占用结案锚不产生换型，活跃任务移入其原计划槽位时换型统计不报重叠。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2'),('M2','T1'),('M2','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2'),('O2','T1'),('O2','T2');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2'),('O2','M1'),('O2','M2');
    """)
    b1_second = case.operation("B1", seq=2, op_type_id="T2", op_type_name="Milling", machine_id="M2", operator_id="O2")
    case.batch("B2")
    b2 = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M2", operator_id="O2")
    case.conn.commit()
    # v1 起点 09-10：B1 两道原计划排在 09-10；实际 B1 前序在 09-09 10:00 零时长报齐，后序在 09-09 11:00-12:00 完工结案。
    v1 = _adopt(case, "r5-m1-v1", _candidate(case, "r5-m1-v1", "B1", "B2", start_date="2026-09-10"))
    b1_orig_start = _rows(case, v1)[case.op_id][1]
    _report(case, v1, case.op_id, 3, "2026-09-09T10:00:00", "2026-09-09T10:00:00", 0, machine="M1", operator="O1")
    _report(case, v1, b1_second, 3, "2026-09-09T11:00:00", "2026-09-09T12:00:00", 1, machine="M2", operator="O2")

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r5-m1-trial-create")
    assert "precedence_violation" not in _codes(draft["validation"]), draft["validation"]
    assert draft["validation"]["issues"] == [], draft["validation"]
    by_op = {task["operation_ref"]: task for task in draft["tasks"]}
    b1_first_task = by_op[operation_ref(case, case.op_id)]
    assert (b1_first_task["start"], b1_first_task["end"]) == ("2026-09-09T10:00:00", "2026-09-09T10:00:00")
    assert b1_first_task["original"]["start"] == b1_orig_start

    # 将活跃的 B2(T2) 移入 B1 第一道(T1) 原先在 M1 上的计划槽位：零占用结案锚不造假切换、不报重叠。
    b2_idx = next(i for i, task in enumerate(draft["tasks"]) if task["operation_ref"] == operation_ref(case, b2))
    moved = changed(case, draft, start=b1_orig_start, machine="M1", operator="O1", task=b2_idx,
                    key="r5-m1-trial-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    after_chg = moved["comparison"]["changeover_common"]["after"]
    assert after_chg["conflict"] is False, after_chg
    assert after_chg["count"] == 0, after_chg

    saved = _save(case, moved, "r5-m1")
    assert saved["comparison"]["changeover_common"]["after"]["conflict"] is False
    assert saved["comparison"]["changeover_common"]["after"]["count"] == 0
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "r5-m1-trial-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert set(_latest_rows(case)) == {b2}


def test_candidate_trial_delivery_reports_closed_out_actual_without_unplanned(candidate_case):
    """R5 MINOR 2：候选同选已结案批次转试调后，交付标明 closed_out_actual、scheduled_operation_count=0、无未安排工序。"""
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "r5-min2-v1", _candidate(case, "r5-min2-v1", "B1", "B2", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2)

    ref = _candidate(case, "r5-min2-v2", "B1", "B2", start_date="2026-09-10")
    draft = create(case, {"base": {"candidate_ref": ref}}, key="r5-min2-trial-0001")
    assert draft["unplanned_operations"] == []
    assert draft["scope_complete"] is True
    by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    assert set(by_batch) == {"B1", "B2"}
    b1 = by_batch["B1"]
    assert b1["before"]["delivery_source"] == "closed_out_actual"
    assert b1["after"]["delivery_source"] == "closed_out_actual"
    assert b1["before"]["scheduled_operation_count"] == 0
    assert b1["after"]["scheduled_operation_count"] == 0
    assert b1["after"]["completion_state"] == "complete"
    assert b1["new_finish_at"] == "2026-09-09T10:00:00"
    saved = _save(case, draft, "r5-min2")
    assert read_scenario(case.conn, saved["scenario_ref"])["unplanned_operations"] == []
    assert set(_rows(case, v1)) == {case.op_id, b2}


def test_backdated_outside_zero_duration_blocks_only_affected_resources_across_all_stages(candidate_case):
    """R5 MAJOR 2：M1/O1 范围外非点事件零时长报工仅阻断用到 M1/O1 的工序；M2/O2 全链路畅通，自动分配自动避开 M1/O1。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    case.batch("B3")
    case.batch("B4")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    b3 = case.operation("B3", machine_id="M1", operator_id="O1")
    b4 = case.operation("B4", machine_id=None, operator_id=None)
    case.conn.commit()
    case.config(auto_assign_enabled="yes")

    # v1 含 B1(M1/O1)+B2(M2/O2)；B1 在 09-09 以正定额零时长报齐结案并随 v2 退出正式计划。
    v1 = _adopt(case, "r5-m2-v1", _candidate(case, "r5-m2-v1", "B1", "B2", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T09:00:00", "2026-09-09T09:00:00", 0, machine="M1", operator="O1")
    v2 = _adopt(case, "r5-m2-v2", _candidate(case, "r5-m2-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    # 1. 回拨起日到 09-09 仅排 M2/O2 的 B2：预检、受理预览、候选生成、候选采用全绿。
    b2_settings = case.settings("B2", start_date="2026-09-09")
    b2_pf = PreflightService(case.conn).evaluate_input(
        b2_settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert not b2_pf.blockers, b2_pf.blockers
    b2_preview = _run_preview(case.conn, case.preflight(b2_settings))
    assert b2_preview["write_context"]["blocked_reasons"] == [], b2_preview["write_context"]
    b2_cand = _candidate(case, "r5-m2-b2", "B2", start_date="2026-09-09")
    assert _tasks(case, b2_cand)[b2][2:] == ("M2", "O2")
    _adoptable(case, b2_cand)

    # 2. 回拨起日到 09-09 排固定在 M1/O1 的 B3：预检、受理预览与采用复核一致报 execution_resource_interval_unknown。
    b3_settings = case.settings("B2", "B3", start_date="2026-09-09")
    b3_pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        b3_settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ))
    b3_task = next(row for row in b3_pf["tasks"] if row["operation_ref"] == operation_ref(case, b3))
    assert b3_task["status"] == "blocked"
    assert "execution_resource_interval_unknown" in {item["code"] for item in b3_task["issues"]}
    assert "execution_resource_interval_unknown" in {item["code"] for item in b3_pf["blockers"]}
    b3_preview = _run_preview(case.conn, case.preflight(b3_settings))
    assert "execution_resource_interval_unknown" in {
        item["code"] for item in b3_preview["write_context"]["blocked_reasons"]
    }

    # 3. 回拨起日到 09-09 自动分配 B4（M1/O1 与 M2/O2 均合格）：预检通过，求解器自动避开 M1/O1 选 M2/O2。
    b4_settings = case.settings("B2", "B4", start_date="2026-09-09")
    b4_pf = PreflightService(case.conn).evaluate_input(
        b4_settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert not b4_pf.blockers, b4_pf.blockers
    b4_cand = _candidate(case, "r5-m2-b4", "B2", "B4", start_date="2026-09-09")
    assert _tasks(case, b4_cand)[b4][2:] == ("M2", "O2")
    _adoptable(case, b4_cand)


def test_old_candidate_with_whole_batch_deferred_now_closed_out_can_be_trialed_and_adopted(candidate_case):
    """R5 MAJOR 3：旧候选 B1 整批待料未排 -> B1 到料排入 v2 并报完结案退出 v3 -> 从旧候选建试调保存并采用成功。"""
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b1_op_ref = operation_ref(case, case.op_id)
    with TransactionManager(case.conn).transaction():
        b1_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": case.ref("material", "STEEL"),
                "required_quantity": 3,
                "available_quantity": 0,
                "operation_ref": b1_op_ref,
                "arrivals": [],
            }],
        }))

    # 1. 生成旧候选：阶段齐套下 B1 整批待料未排，只排了 B2（因存在待料工序，run state 为 partial）。
    old_run = _run(case, "r5-m3-old", "B1", "B2", start_date="2026-09-09", material_strategy="stage")
    assert old_run["state"] == "partial", old_run
    old_cand = old_run["candidates"][0]["candidate_ref"]
    assert set(_tasks(case, old_cand)) == {b2}

    # 2. B1 到料后排入正式计划 v2，09-09 报完工，再随 v3（09-10 起只排 B2）结案退出正式计划。
    with TransactionManager(case.conn).transaction():
        b1_ref = case.ref("batch", "B1")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": material_row_key(b1_ref, 1),
                "material_ref": case.ref("material", "STEEL"),
                "required_quantity": 3,
                "available_quantity": 3,
                "operation_ref": b1_op_ref,
                "arrivals": [],
            }],
        }))
    v2 = _adopt(case, "r5-m3-v2", _candidate(case, "r5-m3-v2", "B1", "B2", start_date="2026-09-09"))
    _report(case, v2, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T10:00:00", 2)
    v3 = _adopt(case, "r5-m3-v3", _candidate(case, "r5-m3-v3", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v3)) == {b2}

    # 3. 从旧候选创建试调、调整 B2、保存并正式采用：不再因 B1 已结案退出而误报 scenario_scope_incomplete。
    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="r5-m3-trial-create")
    assert draft["scope_complete"] is True
    assert draft["unplanned_operations"] == []
    moved = changed(case, draft, start="2026-09-10T10:00:00", machine="M1", operator="O1",
                    key="r5-m3-trial-move")
    assert moved["validation"]["issues"] == [], moved["validation"]
    saved = _save(case, moved, "r5-m3")
    assert saved["scope_complete"] is True and saved["unplanned_operations"] == []
    reread = read_scenario(case.conn, saved["scenario_ref"])
    assert reread["scope_complete"] is True and reread["unplanned_operations"] == []
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"],
                            "r5-m3-trial-adopt", INTENT)
    assert outcome["result"] == "committed", outcome
    assert _latest_rows(case) == {b2: ("B2", "2026-09-10T10:00:00", "2026-09-10T10:45:00")}


def test_closed_out_piece_batch_keeps_active_ordinary_batch_dispatch_and_graph_mode(candidate_case):
    """R5 MAJOR 4：batch_order + graph_analysis_mode=off 下同选已结案分件 B1 与活跃普通 B2，保持原派工与构图模式。"""
    case = candidate_case
    piece_ops = split(case)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    case.config(dispatch_mode="batch_order", graph_analysis_mode="off")

    v1 = _adopt(case, "r5-m4-v1", _candidate(case, "r5-m4-v1", "B1", "B2", start_date="2026-09-09"))
    for idx, ((piece, _seq), op_id) in enumerate(piece_ops.items()):
        start = f"2026-09-09T{8 + idx:02d}:00:00"
        end = f"2026-09-09T{8 + idx:02d}:30:00"
        qty = 3 if piece is None else 1
        _report(case, v1, op_id, qty, start, end, 0.5)

    settings = case.settings("B1", "B2", start_date="2026-09-10")
    business = prepare_run_input(case.conn, settings, case.projections("B1", "B2", start_date="2026-09-10"))
    assert business.piece_scope is not None
    assert business.config.dispatch_mode == "batch_order"
    assert business.config.graph_analysis_mode == "off"

    ref = _candidate(case, "r5-m4-v2", "B1", "B2", start_date="2026-09-10")
    assert set(_tasks(case, ref)) == {b2}
    v2 = _adopt(case, "r5-m4-v2", ref)
    assert set(_rows(case, v2)) == {b2}


def test_voided_closed_out_candidate_returns_trial_base_incomplete_without_error(candidate_case):
    """R6 MAJOR 1：候选生成时已结案的批次在未采用前合法撤销报工，preview_create 与 create 一致报 trial_base_incomplete 且零 500。"""
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "r6-m1-v1", _candidate(case, "r6-m1-v1", "B1", "B2", start_date="2026-09-09"))
    reported = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert reported["result"] == "committed", reported
    report_row = reported["data"]["rows"][0]

    # B1 已结案，生成 09-10 候选（仅含 B2 任务行）。
    cand_ref = _candidate(case, "r6-m1-v2", "B1", "B2", start_date="2026-09-10")
    assert set(_tasks(case, cand_ref)) == {b2}

    # 在建试调前合法撤销 B1 报工：B1 重新变为未报工活跃批次，不再结案。
    voided = case.command(
        "report_void",
        report_row["report_ref"],
        {"original_revision_ref": report_row["revision_ref"], "reason": "误报撤销", "declared_operator": "班组长"},
    )
    assert voided["result"] == "committed", voided

    svc = trial_service(case.conn)
    preview = svc.preview_create({"base": {"candidate_ref": cand_ref}})
    assert "trial_base_incomplete" in _codes(preview["validation"]), preview["validation"]

    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r6-m1-voided-trial")
    assert "trial_base_incomplete" in _codes(draft["validation"]), draft["validation"]
    assert draft["scope_complete"] is False
    assert [item["operation_ref"] for item in draft["unplanned_operations"]] == [operation_ref(case, case.op_id)]
    assert draft["unplanned_operations"][0]["operation_effort"]["after"]["allocation_state"] == "unplanned"
    by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    b1 = by_batch["B1"]
    assert b1["before"]["delivery_source"] == "closed_out_actual"
    assert b1["before"]["planned_finish"] == "2026-09-09T10:00:00"
    assert b1["after"]["delivery_source"] == "planned"
    assert b1["after"]["completion_state"] == "incomplete"
    assert b1["after"]["ordinary_unscheduled_operation_count"] == 1
    assert b1["after"]["planned_finish"] is None


def test_old_candidate_planned_batch_later_closed_out_keeps_before_planned_and_null_cross_source_delta(candidate_case):
    """R6 MAJOR 1 + MAJOR 3：旧候选排在 08:45 的批次后续于 14:00 结案，试调 before 保真 08:45 计划值、after 为 14:00 实绩且跨口径差值为 None。"""
    case = candidate_case
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "r6-bf-v1", _candidate(case, "r6-bf-v1", "B1", "B2", start_date="2026-09-09"))
    old_cand = _candidate(case, "r6-bf-old", "B1", "B2", start_date="2026-09-09")
    assert _tasks(case, old_cand)[case.op_id][1] == datetime(2026, 9, 9, 8, 45)

    # B1 随后在 13:00-14:00 实际完工并随 v2（09-10 起只排 B2）结案退出正式计划。
    _report(case, v1, case.op_id, 3, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1)
    v2 = _adopt(case, "r6-bf-v2", _candidate(case, "r6-bf-v2", "B2", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2}

    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="r6-bf-trial-0001")
    by_batch = {row["batch_id"]: row for row in draft["impacts"]}
    b1 = by_batch["B1"]
    assert b1["old_finish_at"] == "2026-09-09T08:45:00"
    assert b1["before"]["delivery_source"] == "planned"
    assert b1["new_finish_at"] == "2026-09-09T14:00:00"
    assert b1["after"]["delivery_source"] == "closed_out_actual"
    assert b1["shift_hours"] is None
    assert b1["delay_delta_hours"] is None
    assert b1["change_kinds"] == ["unknown"]


def test_multi_segment_actual_occupancy_changeover_events_keep_48_char_row_refs(candidate_case):
    """R6 MINOR 2：多段实际占用中间夹另一批次时，换型事件的 previous_row_ref / next_row_ref 保真为无 :1/:2 后缀的 48 位安排编号。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O1','T2');
    """)
    case.batch("B2")
    b2 = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1")
    case.conn.commit()

    # v1 起点 09-10 含 B1(T1) 和 B2(T2)；B1 在 09-09 于 M1 分两班（08:00-09:00 与 13:00-14:00）报齐结案。
    v1 = _adopt(case, "r6-chg-v1", _candidate(case, "r6-chg-v1", "B1", "B2", start_date="2026-09-10"))
    _report(case, v1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1, machine="M1", operator="O1")
    _report(case, v1, case.op_id, 2, "2026-09-09T13:00:00", "2026-09-09T14:00:00", 1, machine="M1", operator="O1")

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r6-chg-trial-create")
    refs = [task["operation_ref"] for task in draft["tasks"]]
    b2_idx = refs.index(operation_ref(case, b2))
    moved = changed(
        case, draft, start="2026-09-09T10:00:00", machine="M1", operator="O1", task=b2_idx, key="r6-chg-trial-move"
    )
    assert moved["validation"]["issues"] == [], moved["validation"]

    by_op = {task["operation_ref"]: task["row_ref"] for task in moved["tasks"]}
    b1_row_ref = by_op[operation_ref(case, case.op_id)]
    b2_row_ref = by_op[operation_ref(case, b2)]
    events = moved["comparison"]["changeover_common"]["after"]["events"]
    assert len(events) == 2, events
    assert (events[0]["previous_row_ref"], events[0]["next_row_ref"]) == (b1_row_ref, b2_row_ref)
    assert (events[1]["previous_row_ref"], events[1]["next_row_ref"]) == (b2_row_ref, b1_row_ref)
    for event in events:
        for field in ("previous_row_ref", "next_row_ref"):
            assert len(event[field]) == 48 and ":" not in event[field], event

    saved = _save(case, moved, "r6-chg")
    saved_by_op = {task["operation_ref"]: task["row_ref"] for task in saved["tasks"]}
    saved_events = saved["comparison"]["changeover_common"]["after"]["events"]
    assert len(saved_events) == 2, saved_events
    assert (saved_events[0]["previous_row_ref"], saved_events[0]["next_row_ref"]) == (
        saved_by_op[operation_ref(case, case.op_id)],
        saved_by_op[operation_ref(case, b2)],
    )
    assert (saved_events[1]["previous_row_ref"], saved_events[1]["next_row_ref"]) == (
        saved_by_op[operation_ref(case, b2)],
        saved_by_op[operation_ref(case, case.op_id)],
    )
    for event in saved_events:
        for field in ("previous_row_ref", "next_row_ref"):
            assert len(event[field]) == 48 and ":" not in event[field], event


def test_consecutive_held_ops_on_unproven_resource_clear_held_without_predecessor_excluded_or_operation_blocked(
    candidate_case,
):
    """R7 MINOR 2：连续两道保留工序都指派给 unproven 人机时均清掉 held、第二道不叠 predecessor_excluded、零误报 operation_blocked。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1'),('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    b2 = case.operation("B2", machine_id="M2", operator_id="O2")
    case.batch("B3")
    b3_1 = case.operation("B3", seq=1, machine_id="M1", operator_id="O1")
    b3_2 = case.operation("B3", seq=2, machine_id="M1", operator_id="O1")
    b3_3 = case.operation("B3", seq=3, machine_id="M2", operator_id="O2")
    case.conn.commit()

    # v1 含 B1(M1/O1)+B2(M2/O2)；B1 在 09-09 以正定额零时长报齐结案并随 v2 退出正式计划，使 M1/O1 在回拨 09-09 时成为 unproven。
    v1 = _adopt(case, "r7-m2-v1", _candidate(case, "r7-m2-v1", "B1", "B2", start_date="2026-09-09"))
    _report(case, v1, case.op_id, 3, "2026-09-09T09:00:00", "2026-09-09T09:00:00", 0, machine="M1", operator="O1")
    v2 = _adopt(case, "r7-m2-v2", _candidate(case, "r7-m2-v2", "B2", "B3", start_date="2026-09-10"))
    assert set(_rows(case, v2)) == {b2, b3_1, b3_2, b3_3}

    # 回拨到 09-09 并设不重排时段覆盖 B3 三道工序：前两道在 M1/O1 均被置 blocked 且清掉 held，第二道不叠 predecessor_excluded，
    # 第三道在 M2/O2 被前序传播置 skipped 且清掉 held，整体 blockers 零误报 operation_blocked。
    settings = case.settings(
        "B2", "B3", start_date="2026-09-09", end_date="2026-09-15",
        hold_window={"start": "2026-09-09T00:00:00", "end": "2026-09-11T00:00:00"},
    )
    data = project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ))
    by_seq = {row["sequence"]: row for row in data["tasks"] if row["batch_id"] == "B3"}
    for seq in (1, 2):
        assert by_seq[seq]["status"] == "blocked", by_seq[seq]
        assert by_seq[seq]["held"] is None, by_seq[seq]
        assert [item["code"] for item in by_seq[seq]["issues"]] == ["execution_resource_interval_unknown"], by_seq[seq]
    assert by_seq[3]["status"] == "skipped", by_seq[3]
    assert by_seq[3]["held"] is None, by_seq[3]
    assert [(item["code"], item["predecessor_sequence"]) for item in by_seq[3]["issues"]] == [
        ("predecessor_excluded", 2)], by_seq[3]

    blocker_codes = {item["code"] for item in data["blockers"]}
    assert "execution_resource_interval_unknown" in blocker_codes
    assert "operation_blocked" not in blocker_codes, data["blockers"]


def test_in_window_zero_duration_completed_positive_work_blocks_preflight_and_admission_consistently(candidate_case):
    """R7 MINOR 3：正定额零时长完工工序仍在窗口内时，预检与受理同源阻断，并给出已完工种子异常的准确中文说明。"""
    from core.errors import AppError

    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "r7-m3-v1", _candidate(case, "r7-m3-v1", "B1", "B2", start_date="2026-09-09"))
    # B1 正定额工序在 09-09 09:00 以起止同刻零时长报齐完工。
    _report(case, v1, case.op_id, 3, "2026-09-09T09:00:00", "2026-09-09T09:00:00", 0, machine="M1", operator="O1")

    # 1. 仍在窗口内（start_date=09-09）：B1 未结案，预检与受理同源阻断。
    in_window = case.settings("B1", "B2", start_date="2026-09-09")
    pf_data = PreflightService(case.conn).evaluate_input(
        in_window, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    b1_ref = operation_ref(case, case.op_id)
    review_blockers = [
        item for item in pf_data.blockers
        if item["code"] == "execution_review_required" and item.get("operation_ref") == b1_ref
    ]
    assert len(review_blockers) == 1, pf_data.blockers
    assert "排程种子" in review_blockers[0]["message"]
    assert "尚未完工" not in review_blockers[0]["message"]
    assert "operation_blocked" not in {item["code"] for item in pf_data.blockers}

    preview = _run_preview(case.conn, case.preflight(in_window))
    assert preview["write_context"]["capabilities"]["scheduling.run"] is False
    assert "execution_review_required" in {item["code"] for item in preview["write_context"]["blocked_reasons"]}

    with pytest.raises(AppError) as guard_err:
        prepare_run_input(case.conn, in_window, case.projections("B1", "B2", start_date="2026-09-09"))
    assert guard_err.value.details["reason"] == "execution_ledger_requires_reconciliation"
    assert guard_err.value.details["execution_state"] == "complete"
    assert "排程种子" in guard_err.value.message
    assert "尚未完工" not in guard_err.value.message

    # 2. 排产起日调到该批次完工之后（start_date=09-10）：B1 已整批结案，预检与受理畅通。
    next_day = case.settings("B1", "B2", start_date="2026-09-10")
    pf_next = PreflightService(case.conn).evaluate_input(
        next_day, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    )
    assert not pf_next.blockers, pf_next.blockers
    preview_next = _run_preview(case.conn, case.preflight(next_day))
    assert preview_next["write_context"]["blocked_reasons"] == [], preview_next["write_context"]


def _setup_merged_external_batch(case, *, batch_id="EXT_M", quantity=2):
    conn = case.conn
    conn.executescript("""
        INSERT OR IGNORE INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT OR IGNORE INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT OR IGNORE INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT OR IGNORE INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT_M','Merged Ext Part','yes');
        INSERT OR IGNORE INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('GM1','P_EXT_M',10,20,'merged',172800000000,'S1');
        INSERT OR IGNORE INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id)
        VALUES ('P_EXT_M',10,'EXT','External','external','S1',86400000000,'GM1'),
               ('P_EXT_M',20,'EXT','External','external','S1',86400000000,'GM1');
    """)
    with TransactionManager(conn).transaction():
        conn.execute(
            "INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
            "VALUES (?,'P_EXT_M',?,'2026-09-25','yes')",
            (batch_id, quantity),
        )
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        part_ops = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT_M" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT_M"}
        writer.copy_prepared_templates([TemplateCopyTarget(batch_id, writer.prepare_templates(part_ops, facts=facts, groups=groups))])
    ext_first, ext_second = [
        row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))
    ]
    conn.commit()
    return ext_first, ext_second


def _correct_latest_report(case, op_id, *, start, end):
    row = case.conn.execute(
        "SELECT r.report_ref, r.current_revision_ref FROM WorkbenchProductionReports r "
        "JOIN WorkbenchPlanSourceRefs psr ON psr.ref = r.operation_ref "
        "WHERE psr.active=1 AND psr.source_key=? AND r.voided=0 "
        "ORDER BY r.recorded_at DESC LIMIT 1",
        (str(op_id),),
    ).fetchone()
    assert row is not None
    report_ref, revision_ref = row
    outcome = case.command(
        "correct",
        report_ref,
        {
            "original_revision_ref": revision_ref,
            "reason": "现场更正外协时间",
            "actual_start": start,
            "actual_end": end,
        },
    )
    assert outcome["result"] == "committed", outcome


def test_split_merged_external_cycle_stays_unclosed_across_selection_preflight_adoption_until_aligned(candidate_case):
    """R9 MAJOR 1：合并外协未改齐时次日起日绝不结案锁死更正出口；选批可见、预检勾选/未勾选、
    受理、候选采用提前出口均报 external_cycle_actuals_differ，改齐后正常结案退出。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository

    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_M", quantity=2)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()

    # v1 含 B1、EXT_M（两道合并外协）、B2。
    v1 = _adopt(case, "r9-m1-v1", _candidate(case, "r9-m1-v1", "B1", "EXT_M", "B2", start_date="2026-09-09"))
    # 两道合并外协先按同一周期报完工（均在 09-11 00:00 之前完工）。
    _external(case, v1, ext_first, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _external(case, v1, ext_second, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")

    # 先在一致状态下生成次日（09-11）仅排 B1 + B2 的健康候选，并取得真实可用写票。
    healthy_cand = _candidate(case, "r9-m1-healthy", "B1", "B2", start_date="2026-09-11")
    adopter = candidate_adoption(case.conn)
    healthy_preview = adopter.preview(healthy_cand)
    assert healthy_preview["validation"]["can_adopt"] is True, healthy_preview
    healthy_token = healthy_preview["write_context"]["write_token"]

    # 现场把第 1 道外协更正到另一时间（仍 <= 09-11 00:00），使同组两道时间不一致（半途未改齐）。
    _correct_latest_report(case, ext_first, start="2026-09-09T09:00:00", end="2026-09-10T09:00:00")

    # 1. 选批 SQL 在次日起日（排除 completed 且 active_for_start_date=2026-09-11）必须仍可见 EXT_M。
    query_filter = {
        "batch_ids": None,
        "column_filters": {"status": ["pending", "processing"]},
        "active_for_start_date": "2026-09-11",
        "query": "",
        "status": None,
    }
    candidates_stage1 = WorkbenchBatchListRepository(case.conn).query_candidates_stage1(query_filter)
    assert "EXT_M" in {row["batch_id"] for row in candidates_stage1}, candidates_stage1

    # 2. 预检：勾选 EXT_M 或仅勾选 B1 + B2（未勾选 EXT_M），在 09-11 起日均必须报 external_cycle_actuals_differ。
    for selected_batches in (("EXT_M", "B2"), ("B1", "B2")):
        settings = case.settings(*selected_batches, start_date="2026-09-11")
        pf = PreflightService(case.conn).evaluate_input(
            settings, material_day="2026-09-11", evaluated_at=datetime(2026, 9, 11, 12)
        )
        split_blockers = [item for item in pf.blockers if item["code"] == "external_cycle_actuals_differ"]
        assert len(split_blockers) == 1, pf.blockers
        assert split_blockers[0]["batch_id"] == "EXT_M"
        adm_preview = _run_preview(case.conn, case.preflight(settings))
        assert adm_preview["write_context"]["capabilities"]["scheduling.run"] is False
        assert "external_cycle_actuals_differ" in {
            item["code"] for item in adm_preview["write_context"]["blocked_reasons"]
        }

    # 3. 候选采用提前出口：真实票在 preview 与 adopt 均保留 snapshot_stale 并附带 external_cycle_actuals_differ；
    #    错票在第 0 步直接返回 stale_write。
    blocked_preview = adopter.preview(healthy_cand)
    assert blocked_preview["validation"]["can_adopt"] is False
    preview_codes = [item["code"] for item in blocked_preview["validation"]["issues"]]
    assert preview_codes[0] == "snapshot_stale"
    assert "external_cycle_actuals_differ" in preview_codes, blocked_preview

    with pytest.raises(WorkbenchCommandRejected) as adopt_bad_token:
        adopter.adopt(healthy_cand, "0" * 32, "r9-m1-adopt-fake-001", INTENT)
    assert adopt_bad_token.value.code == "stale_write"

    with pytest.raises(WorkbenchCommandRejected) as adopt_stale:
        adopter.adopt(healthy_cand, healthy_token, "r9-m1-adopt-stale-001", INTENT)
    assert adopt_stale.value.code == "snapshot_stale"
    assert "external_cycle_actuals_differ" in {item["code"] for item in adopt_stale.value.conflicts}

    # 4. 改齐第 2 道外协后：选批在次日起日正常隐藏、预检/受理/采用全部通过，EXT_M 正常结案退出 v2。
    _correct_latest_report(case, ext_second, start="2026-09-09T09:00:00", end="2026-09-10T09:00:00")
    after_align = WorkbenchBatchListRepository(case.conn).query_candidates_stage1(query_filter)
    assert "EXT_M" not in {row["batch_id"] for row in after_align}, after_align

    v2 = _adopt(case, "r9-m1-v2", _candidate(case, "r9-m1-v2", "B1", "B2", start_date="2026-09-11"))
    assert set(_rows(case, v2)) == {case.op_id, b2}


def test_partially_reported_merged_external_member_blocks_preflight_and_adoption_with_the_same_code(candidate_case):
    """A-01：v1 正式采用含合并外协组 EXT_M 的计划并生成下一版候选后，第 1 道合并外协只报了一半（1/2 件）。排产检查与候选
    采用预览对这道工序报同一个码（合并外协组报工待核对）、同一个现场处置入口；采用顶层仍是候选约束没有通过复核。"""
    case = candidate_case
    ext_first, _ext_second = _setup_merged_external_batch(case, batch_id="EXT_M", quantity=2)
    v1 = _adopt(case, "a01-v1", _candidate(case, "a01-v1", "B1", "EXT_M", start_date="2026-09-09"))
    next_candidate = _candidate(case, "a01-v2", "B1", "EXT_M", start_date="2026-09-09")
    _external(case, v1, ext_first, 1, "2026-09-09T08:00:00", "2026-09-09T18:00:00")

    pf = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "EXT_M", start_date="2026-09-09"), material_day="2026-09-09",
        evaluated_at=datetime(2026, 9, 10, 12),
    )
    ref = operation_ref(case, ext_first)
    pf_items = [item for item in pf.blockers if item["operation_ref"] == ref]
    preview = candidate_adoption(case.conn).preview(next_candidate)
    assert preview["validation"]["can_adopt"] is False
    issues = preview["validation"]["issues"]
    assert issues[0]["code"] == "candidate_constraint_unproven", issues
    adoption_items = [item for item in issues if item.get("operation_ref") == ref]
    assert [(item["code"], item["disposition_target"]) for item in pf_items] == [
        (item["code"], item["disposition_target"]) for item in adoption_items
    ] == [("execution_ledger_requires_reconciliation", {
        "operation_ref": ref, "operation_code": pf_items[0]["operation_code"],
        "batch_ref": pf_items[0]["batch_ref"], "batch_id": "EXT_M",
    })]


def test_merged_external_partial_start_conflict_detected_while_unreported_peer_derives_cycle(candidate_case):
    """R9 MAJOR 1 反方精炼：同组合并外协一道完工、另一道未报工时不判冲突（正常派生周期）；
    但若另一道已部分报工且 first_actual_start 不同，预检立即报 external_cycle_actuals_differ。"""
    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_P", quantity=2)
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()

    v1 = _adopt(case, "r9-m1p-v1", _candidate(case, "r9-m1p-v1", "B1", "EXT_P", "B2", start_date="2026-09-09"))
    # 第 1 道完工（09-09 08:00 至 09-10 08:00），第 2 道未报工：不判冲突并派生固定周期。
    _external(case, v1, ext_first, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    settings = case.settings("EXT_P", "B2", start_date="2026-09-09")
    pf_ok = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 12)
    )
    assert not pf_ok.blockers, pf_ok.blockers

    # 第 2 道先按同一开工时间部分报工（1/2 件，结束时间 09-09 18:00 不等同整道完工）：不判外协周期分裂。
    _external(case, v1, ext_second, 1, "2026-09-09T08:00:00", "2026-09-09T18:00:00")
    pf_partial_same = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 12)
    )
    assert "external_cycle_actuals_differ" not in {item["code"] for item in pf_partial_same.blockers}

    # 更正第 2 道部分报工的开工时间到 09-09 09:00：与第 1 道 first_actual_start 不一致，立即报分裂。
    _correct_latest_report(case, ext_second, start="2026-09-09T09:00:00", end="2026-09-09T18:00:00")
    pf_partial_diff = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 12)
    )
    assert "external_cycle_actuals_differ" in {item["code"] for item in pf_partial_diff.blockers}


def test_candidate_closed_out_merged_external_split_before_and_after_trial_create(candidate_case):
    """R10 MAJOR 1 & MINOR 3：候选原已结案合并外协批（无任务行）在建试调前后发生周期分裂时，
    建稿、预检与 409 采用均带出 external_cycle_actuals_differ 且不误伤健康兄弟批次交付。"""
    from core.models.workbench_command import WorkbenchCommandRejected

    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_M", quantity=2)
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()

    v1 = _adopt(case, "r10-ext-v1", _candidate(case, "r10-ext-v1", "B1", "EXT_M", "B2", start_date="2026-09-09"))
    _external(case, v1, ext_first, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _external(case, v1, ext_second, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")

    # 生成 09-11 候选（含 B1 + EXT_M + B2）：覆盖 v1 全部活跃工序，EXT_M 已结案无任务行，候选仅含 B1 与 B2 任务行。
    cand_ref = _candidate(case, "r10-ext-cand", "B1", "EXT_M", "B2", start_date="2026-09-11")
    assert set(_tasks(case, cand_ref)) == {case.op_id, b2}

    # 1. 分裂前先建试调草稿、保存并取得真实可用写票：此时 EXT_M 整批结案，scope_complete=True。
    draft_before = create(case, {"base": {"candidate_ref": cand_ref}}, key="r10-ext-trial-before")
    assert draft_before["scope_complete"] is True
    assert draft_before["validation"]["issues"] == [], draft_before["validation"]
    saved_before = _save(case, draft_before, "r10-ext-before")
    adopter = trial_adoption(case.conn)
    before_preview = adopter.preview(saved_before["scenario_ref"])
    assert before_preview["validation"]["can_adopt"] is True, before_preview
    before_token = before_preview["write_context"]["write_token"]

    # 2. 现场把第 1 道外协更正为另一周期（仍 <= 09-11 00:00），使同组周期分裂。
    _correct_latest_report(case, ext_first, start="2026-09-09T09:00:00", end="2026-09-10T09:00:00")

    # 3. 建稿后分裂：已保存方案的 adopt-preview 与持真实票 adopt 均保留 snapshot_stale 并恰附带 1 条 EXT_M 的分裂冲突；
    #    错票在第 0 步直接返回 stale_write。
    stale_preview = adopter.preview(saved_before["scenario_ref"])
    assert stale_preview["validation"]["can_adopt"] is False
    stale_issues = stale_preview["validation"]["issues"]
    assert stale_issues[0]["code"] == "snapshot_stale", stale_issues
    stale_splits = [item for item in stale_issues if item["code"] == "external_cycle_actuals_differ"]
    assert len(stale_splits) == 1 and stale_splits[0]["batch_id"] == "EXT_M", stale_issues

    with pytest.raises(WorkbenchCommandRejected) as stale_fake:
        adopter.adopt(saved_before["scenario_ref"], "0" * 32, "r10-ext-adopt-fake-01", INTENT)
    assert (stale_fake.value.code, stale_fake.value.status) == ("stale_write", 409)

    with pytest.raises(WorkbenchCommandRejected) as stale_adopt:
        adopter.adopt(saved_before["scenario_ref"], before_token, "r10-ext-adopt-stale-01", INTENT)
    assert (stale_adopt.value.code, stale_adopt.value.status) == ("snapshot_stale", 409)
    assert [item["batch_id"] for item in stale_adopt.value.conflicts if item["code"] == "external_cycle_actuals_differ"] == ["EXT_M"]

    # 4. 建稿前已分裂：新建试调草稿同时报出带 batch_id='EXT_M' 的 trial_base_incomplete 与 external_cycle_actuals_differ，
    #    无 execution_anchor_unproven 假阻断，且不连坐健康兄弟批次 B2 交付。
    draft_after = create(case, {"base": {"candidate_ref": cand_ref}}, key="r10-ext-trial-after")
    assert draft_after["scope_complete"] is False
    after_issues = draft_after["validation"]["issues"]
    assert "execution_anchor_unproven" not in _codes(draft_after["validation"]), after_issues
    incomplete_issues = [item for item in after_issues if item["code"] == "trial_base_incomplete"]
    split_issues = [item for item in after_issues if item["code"] == "external_cycle_actuals_differ"]
    assert [item.get("batch_id") for item in incomplete_issues] == ["EXT_M"], after_issues
    assert [item.get("batch_id") for item in split_issues] == ["EXT_M"], after_issues

    by_batch = {row["batch_id"]: row for row in draft_after["impacts"]}
    assert "trial_constraints_blocked" in by_batch["EXT_M"]["after"]["issues"]
    assert by_batch["EXT_M"]["new_finish_at"] is None
    assert "trial_constraints_blocked" not in by_batch["B2"]["after"]["issues"]
    assert by_batch["B2"]["new_finish_at"] is not None

    # 保存该残缺方案后，adopt-preview 保留 scenario_scope_incomplete 并附带 EXT_M 实时分裂明细（不签发写票）；
    # 伪造错票在第 0 步直接返回 409 stale_write。
    saved_after = _save(case, draft_after, "r10-ext-after")
    inc_preview = adopter.preview(saved_after["scenario_ref"])
    assert inc_preview["validation"]["can_adopt"] is False
    assert inc_preview["write_context"]["write_token"] is None
    inc_issues = inc_preview["validation"]["issues"]
    assert inc_issues[0]["code"] == "scenario_scope_incomplete", inc_issues
    inc_splits = [item for item in inc_issues if item["code"] == "external_cycle_actuals_differ"]
    assert len(inc_splits) == 1 and inc_splits[0]["batch_id"] == "EXT_M", inc_issues

    with pytest.raises(WorkbenchCommandRejected) as inc_adopt:
        adopter.adopt(saved_after["scenario_ref"], "0" * 32, "r10-ext-adopt-inc-01", INTENT)
    assert (inc_adopt.value.code, inc_adopt.value.status) == ("stale_write", 409)


def test_same_baseline_trial_adoption_surfaces_other_official_batch_merged_external_split(candidate_case):
    """R11-MINOR 2：同版试调采用时，正式计划另一批建稿前已合并外协分裂，无论试调原选完整还是不完整，
    预检与 409 error.conflicts 均完整带出受影响分裂批次 batch_id。"""
    from core.models.workbench_command import WorkbenchCommandRejected

    case = candidate_case
    ext_first, ext_second = _setup_merged_external_batch(case, batch_id="EXT_M", quantity=2)
    case.batch("B2")
    case.operation("B2")
    case.batch("B3")
    case.operation("B3", seq=1)
    case.operation("B3", seq=2, machine_id=None, operator_id=None)
    case.conn.commit()

    # 先在无正式计划时生成两份 09-11 候选（范围均不含 EXT_M）：
    # 1) cand_complete：选 B1、B2，工序齐全（scope_complete=True）且与后续正式计划无占用冲突；
    # 2) cand_incomplete：选 B1、B2、B3（B3 第 2 道缺设备按 exclude 排除），原选不完整（scope_complete=False）。
    cand_complete = _candidate(case, "r11-m2-complete", "B1", "B2", start_date="2026-09-11")
    incomplete_run = _run(
        case,
        "r11-m2-incomplete",
        "B1",
        "B2",
        "B3",
        start_date="2026-09-11",
        missing_resource_policy="exclude",
    )
    assert incomplete_run["state"] == "partial", incomplete_run
    cand_incomplete = incomplete_run["candidates"][0]["candidate_ref"]

    # 随后发布含 B1、EXT_M、B2 的正式计划 v1；EXT_M 先按同周期报完工，再更正制造合并外协周期分裂。
    v1 = _adopt(case, "r11-m2-v1", _candidate(case, "r11-m2-v1", "B1", "EXT_M", "B2", start_date="2026-09-09"))
    _external(case, v1, ext_first, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _external(case, v1, ext_second, 2, "2026-09-09T08:00:00", "2026-09-10T08:00:00")
    _correct_latest_report(case, ext_first, start="2026-09-09T09:00:00", end="2026-09-10T09:00:00")

    adopter = trial_adoption(case.conn)

    # 路径 ①：原选完整（B1、B2）+ 正式计划另一批（EXT_M）建稿前已分裂。
    draft_complete = create(case, {"base": {"candidate_ref": cand_complete}}, key="r11-m2-trial-complete")
    assert draft_complete["scope_complete"] is True
    assert draft_complete["validation"]["issues"] == [], draft_complete["validation"]
    saved_complete = _save(case, draft_complete, "r11-m2-complete")

    complete_preview = adopter.preview(saved_complete["scenario_ref"])
    assert complete_preview["validation"]["can_adopt"] is False
    assert complete_preview["write_context"]["write_token"] is None
    complete_splits = [
        item for item in complete_preview["validation"]["issues"]
        if item["code"] == "external_cycle_actuals_differ"
    ]
    assert [item["batch_id"] for item in complete_splits] == ["EXT_M"], complete_preview["validation"]
    assert all("op_id" not in item for item in complete_preview["validation"]["issues"])

    with pytest.raises(WorkbenchCommandRejected) as complete_adopt:
        adopter.adopt(saved_complete["scenario_ref"], "0" * 32, "r11-m2-adopt-complete", INTENT)
    assert (complete_adopt.value.code, complete_adopt.value.status) == ("stale_write", 409)

    # 路径 ②：原选不完整（仅 B3 缺第 2 道）+ 正式计划另一批（EXT_M）分裂。
    draft_incomplete = create(case, {"base": {"candidate_ref": cand_incomplete}}, key="r11-m2-trial-incomplete")
    assert draft_incomplete["scope_complete"] is False
    saved_incomplete = _save(case, draft_incomplete, "r11-m2-incomplete")

    incomplete_preview = adopter.preview(saved_incomplete["scenario_ref"])
    assert incomplete_preview["validation"]["can_adopt"] is False
    assert incomplete_preview["write_context"]["write_token"] is None
    incomplete_issues = incomplete_preview["validation"]["issues"]
    assert incomplete_issues[0]["code"] == "scenario_scope_incomplete", incomplete_issues
    assert [
        item["batch_id"]
        for item in incomplete_issues
        if item["code"] == "external_cycle_actuals_differ"
    ] == ["EXT_M"]

    with pytest.raises(WorkbenchCommandRejected) as incomplete_adopt:
        adopter.adopt(saved_incomplete["scenario_ref"], "0" * 32, "r11-m2-adopt-incomplete", INTENT)
    assert (incomplete_adopt.value.code, incomplete_adopt.value.status) == ("stale_write", 409)


def _assert_arrangement_changes(data, moved):
    """``data``（草稿或方案）里只有 ``moved``（工序编号 → 批次号）的任务改了安排并换了设备：任务、批次与汇总同一口径。"""
    assert {task["operation_ref"] for task in data["tasks"] if task["changed"]} == set(moved)
    batches = {row["batch_id"]: row for row in data["impacts"]}
    assert {batch_id for batch_id, row in batches.items() if row["op_changed"] > 0} == set(moved.values())
    assert all(row["op_changes_state"] == "complete" and isinstance(row["machine_change_count"], int) for row in batches.values())
    assert {batch_id for batch_id, row in batches.items() if row["machine_change_count"] > 0} == set(moved.values())
    assert data["comparison"]["changed_operations"] == data["comparison"]["moved_operations"] == len(moved)


def test_closed_out_rows_of_an_official_trial_never_count_as_changed(candidate_case):
    """U1：正式计划 v1 排了 B1 与 B2，B1 在计划开工前就报齐完工、整批结案。从 v1 建稿时它的行按实绩固定在实际时段，
    和原安排不一样，但它只是背景：草稿、保存的返回与重读的方案都不把它算作调整或换设备，只有挪到 M2 的 B2 算。"""
    case = candidate_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.batch("B2")
    b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "u1-v1", _candidate(case, "u1-v1", "B1", "B2", start_date="2026-09-10"))
    _report(case, v1, case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T08:45:00", 0.75)
    b1_ref, b2_ref = operation_ref(case, case.op_id), operation_ref(case, b2)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="u1-closed-out-trial-create")
    b1 = next(task for task in draft["tasks"] if task["operation_ref"] == b1_ref)
    assert b1["execution_anchor"]["basis"] == "completed_actuals"
    assert (b1["start"], b1["end"]) == ("2026-09-09T08:00:00", "2026-09-09T08:45:00")
    assert (b1["original"]["start"], b1["original"]["end"]) != (b1["start"], b1["end"])
    _assert_arrangement_changes(draft, {})

    index = [task["operation_ref"] for task in draft["tasks"]].index(b2_ref)
    moved = changed(case, draft, start="2026-09-10T13:00:00", machine="M2", operator="O2", task=index,
                    key="u1-closed-out-trial-move")
    _assert_arrangement_changes(moved, {b2_ref: "B2"})
    saved = _save(case, moved, "u1-closed-out")
    _assert_arrangement_changes(saved, {b2_ref: "B2"})
