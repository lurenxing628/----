"""A real partial run (stage material deferral) keeps its schedulable candidate adoptable and guarded, unless the
deferred operation is one the last official plan arranged."""
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import us_to_iso
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import BASE, INTENT, api, service, snapshot
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import connect, create, written_draft
from tests.workbench.trial_support import service as trial_service
from tests.workbench.trial_support import trial_case as _trial_case


@pytest.fixture(name="trial_case")
def _case(tmp_path):
    yield from _trial_case.__wrapped__(tmp_path)


def persisted_partial_run(case, *batch_ids, **settings):
    """Real worker run whose second operation of B1 waits for material under stage release."""
    require_steel(case, {"B1": [(case.operation(seq=2), [])]})
    accepted = case.accept(settings=case.settings(*batch_ids, material_strategy="stage", **settings))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "partial"
    assert result["candidates"] and all(row["task_count"] == 1 for row in result["candidates"])
    return result


def test_partial_run_candidate_http_preview_and_real_adoption(trial_case):
    case = trial_case
    result = persisted_partial_run(case)
    ref = result["candidates"][0]["candidate_ref"]
    client = api(case)
    before = snapshot(case.conn)
    preview = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]
    assert preview["validation"]["can_adopt"] is True, preview
    assert preview["task_count"] == 1
    assert snapshot(case.conn) == before
    response = client.post(BASE + ref + "/adopt", json={"write_token": preview["write_context"]["write_token"],
                           "request_key": "partial-candidate-real-adopt", "input": INTENT})
    assert response.status_code == 200, response.get_json()
    assert [row[0] for row in case.conn.execute("SELECT op_id FROM Schedule")] == [case.op_id]
    assert case.conn.execute("SELECT state FROM WorkbenchRunJobs WHERE run_ref=?", (result["run_ref"],)).fetchone()[0] == "partial"
    actual = list(case.conn.execute("SELECT op_id,machine_id,operator_id,start_time,end_time FROM Schedule ORDER BY op_id"))
    expected = [
        {**dict(row), "start_time": us_to_iso(row["start_us"]), "end_time": us_to_iso(row["end_us"])}
        for row in case.conn.execute(
            "SELECT op_id, source, machine_id, operator_id, start_us, end_us, retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? ORDER BY ordinal",
            (ref,),
        )
    ]
    normalized = [tuple(row[:3]) + tuple(datetime.fromisoformat(value).isoformat() for value in row[3:]) for row in actual]
    assert normalized == [tuple(item[key] for key in (
        "op_id", "machine_id", "operator_id", "start_time", "end_time")) for item in sorted(expected, key=lambda item: item["op_id"])]


def test_material_wait_does_not_mask_another_skipped_batch(trial_case):
    """B1 第二道工序按工序齐套合法待料，B2 缺设备且选了“缺资源就不排”被跳过：待料不掩盖 B2 的跳过，采用预览点名
    B2 拒绝，也不把待料的 B1 当成另外的缺口。"""
    case = trial_case
    case.batch("B2")
    case.operation(batch="B2", machine_id=None)
    result = persisted_partial_run(case, "B1", "B2", missing_resource_policy="exclude")
    before = snapshot(case.conn)
    denied = service(case.conn).preview(result["candidates"][0]["candidate_ref"])
    assert denied["validation"]["can_adopt"] is False
    issue, = denied["validation"]["issues"]
    assert issue["code"] == "candidate_incomplete"
    assert issue["message"] == (
        "这次排产以下批次有工序本次跳过，且不符合按工序齐套暂缓条件（B2），结果只能查看、不能采用。"
        "请先按跳过原因补齐资料或调整排产范围后重新排产。")
    assert snapshot(case.conn) == before


def test_partial_run_candidate_creates_trial_without_false_scope_issue(trial_case):
    case = trial_case
    ref = persisted_partial_run(case)["candidates"][0]["candidate_ref"]
    svc = trial_service(case.conn)
    intent = {"base": {"candidate_ref": ref}}
    preview = svc.preview_create(intent)
    assert not any(row["code"] == "trial_base_incomplete" for row in preview["validation"]["issues"]), preview
    draft = written_draft(svc, svc.create(intent, preview["write_context"]["write_token"], "partial-candidate-real-trial"))
    assert draft["tasks_complete"] is True and len(draft["tasks"]) == 1
    assert not any(row["code"] == "trial_base_incomplete" for row in draft["validation"]["issues"])
    assert case.conn.execute("SELECT COUNT(*) FROM Schedule").fetchone()[0] == 0


def test_partial_run_does_not_bypass_post_preview_drift_from_another_connection(trial_case):
    case = trial_case
    ref = persisted_partial_run(case)["candidates"][0]["candidate_ref"]
    svc = service(case.conn)
    preview = svc.preview(ref)
    assert preview["validation"]["can_adopt"] is True
    other = connect(case.path)
    try:
        other.execute("UPDATE BatchOperations SET unit_us=7200000000 WHERE id=?", (case.op_id,))
        other.commit()
    finally:
        other.close()
    before = snapshot(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as exc:
        svc.adopt(ref, preview["write_context"]["write_token"], "partial-candidate-stale-adopt", INTENT)
    assert exc.value.code == "snapshot_stale"
    assert snapshot(case.conn) == before
    assert case.conn.execute("SELECT COUNT(*) FROM Schedule").fetchone()[0] == 0


def require_steel(case, needs):
    """经公开批次物料服务给工序登记钢材需求：``needs`` 是批次号 → [(工序编号, 登记的分次到料)]，每道各要 3 件、现存 0 件。"""
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    for batch, rows in needs.items():
        batch_ref = case.ref("batch", batch)
        changes = normalize_material_changes({"removed_keys": [], "rows": [{
            "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
            "available_quantity": 0, "arrivals": arrivals,
            "operation_ref": case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                               (str(op_id),)).fetchone()[0],
        } for op_id, arrivals in rows]})
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                                   mode="single_instance", target_ref=batch_ref)
            WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, changes)


def adopt_unchecked_official(case, key, *batch_ids):
    """不查齐套排产并正式采用：所选批次的全部工序都排进第一版正式计划。"""
    official = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key=key + "-run", settings=case.settings(*batch_ids, ready_check=False))["run_ref"],
        admit_claim=nullcontext(True))
    assert official["state"] == "complete", official
    adopter = service(case.conn)
    official_ref = official["candidates"][0]["candidate_ref"]
    checked = adopter.preview(official_ref)
    adopter.adopt(official_ref, checked["write_context"]["write_token"], key + "-adopt", INTENT)


def official_deferral_warnings(case, settings):
    """排产检查按批次预告的“上一版正式计划已排的工序本次待料”：(批次号, 批次编号, 提示)。"""
    data = PreflightService(case.conn).evaluate_input(
        settings, material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ).data
    assert data["blockers"] == []
    return [(item["batch_id"], item["batch_ref"], item["message"]) for item in data["warnings"]
            if item["code"] == "official_deferred_not_adoptable"]


def adoption_refusals(case, settings, key):
    """按 ``settings`` 真实重排出待料的部分结果，候选采用与从这个候选建的试调采用各自拒绝的问题清单；两次预览都不写库。"""
    rerun = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key=key + "-run", settings=settings)["run_ref"], admit_claim=nullcontext(True))
    assert rerun["state"] == "partial", rerun
    candidate_ref = rerun["candidates"][0]["candidate_ref"]
    before = snapshot(case.conn)
    candidate_issues = service(case.conn).preview(candidate_ref)["validation"]["issues"]
    assert snapshot(case.conn) == before
    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key=key + "-trial")
    saved = trial_service(case.conn).save(draft["draft_ref"], {"name": "Official deferral " + key},
                                          draft["write_context"]["write_token"], key + "-save")["data"]
    before = snapshot(case.conn)
    trial_issues = trial_adoption_service(case.conn).preview(saved["scenario_ref"])["validation"]["issues"]
    assert snapshot(case.conn) == before
    return candidate_issues, trial_issues


def refused_scope(happened, steps):
    """候选采用与试调采用对同一正式范围缺口（发生了什么、下一步）的拒绝。"""
    return ([{"code": "official_scope_not_covered", "severity": "blocker",
              "message": f"{happened}，这个候选方案只能查看、不能采用，正式计划没有改动。请{steps}后重新排产。"}],
            [{"code": "official_scope_not_covered", "severity": "blocker",
              "message": f"{happened}，这份试调方案只能查看、不能正式采用，正式计划没有改变。"
                         f"请{steps}后重新排产，再基于新的排产结果试调。"}])


#: 到料晚于排产日期范围：到料日晚于这次的结束日期 2026-09-25。
_LATE = [{"arrival_date": "2026-09-30", "quantity": 3}]
_BOTH_CAUSES = "有的因缺料、有的因到料晚于排产日期范围"
_BOTH_STEPS = "为缺料的工序补齐物料、为到料晚于排产日期范围的工序调整排产日期范围"
#: 等料情形 → (B1 从第 2 道起每道等料工序登记的分次到料, 暂未安排的原因, 下一步)。
_DEFERRALS = {
    "material_not_ready": (([],), "因缺料", "补齐物料"),
    "material_after_window": ((_LATE,), "因到料晚于排产日期范围", "调整排产日期范围"),
    "both": ((_LATE, []), _BOTH_CAUSES, _BOTH_STEPS),
}


@pytest.mark.parametrize("reason", sorted(_DEFERRALS))
def test_official_operation_turned_material_wait_is_refused_with_material_guidance(trial_case, reason):
    """B1 从第 2 道起的工序登记了没到齐（或到料晚于排产日期范围）的物料，两种都有时第 2 道晚到、第 3 道缺料；上一版正式计划
    没查齐套，排了 B1 的全部工序。全选 B1 按工序齐套重排时这些工序转为待料。批次已经选全：排产检查照常允许排产，按批次
    预告结果不能正式采用；候选采用与从这个候选建的试调采用都按实际出现的待料原因逐项给出对应的下一步，不再让人选全批次。"""
    case = trial_case
    arrivals, cause, remedy = _DEFERRALS[reason]
    waiting = [(case.operation(seq=seq), stage) for seq, stage in enumerate(arrivals, start=2)]
    require_steel(case, {"B1": waiting})
    adopt_unchecked_official(case, "official-deferral-v1")
    assert sorted(row[0] for row in case.conn.execute("SELECT op_id FROM Schedule")) == sorted(
        [case.op_id] + [op_id for op_id, _ in waiting])

    settings = case.settings(material_strategy="stage")
    assert official_deferral_warnings(case, settings) == [(
        "B1", case.ref("batch", "B1"),
        f"这批有上一版正式计划已排的工序本次{cause}暂未安排，排出的结果只能查看、不能采用。请{remedy}后再正式排产。")]
    assert adoption_refusals(case, settings, "official-deferral-v2") == refused_scope(
        f"上一版正式计划已排的 {len(waiting)} 道工序本次{cause}暂未安排", remedy)


def test_deferral_reasons_of_different_batches_each_get_their_own_step(trial_case):
    """B1 第 2 道缺料、没有到货，B2 第 2 道（在 M2/O2）到料晚于排产日期范围；上一版正式计划没查齐套，两批四道工序都排了。
    按工序齐套重排：排产检查按批各自指引，候选采用与试调采用逐项说清缺料的补料、晚到的调整排产日期范围。只把排产日期范围
    延到到料之后再排，B2 那道排上了，B1 仍缺料：两种采用仍拒绝，只剩补料这一步。"""
    case = trial_case
    case.batch("B2")
    b1_wait = case.operation(seq=2)
    case.operation("B2", machine_id="M2", operator_id="O2")
    b2_wait = case.operation("B2", seq=2, machine_id="M2", operator_id="O2")
    require_steel(case, {"B1": [(b1_wait, [])], "B2": [(b2_wait, _LATE)]})
    adopt_unchecked_official(case, "mixed-deferral-v1", "B1", "B2")

    settings = case.settings("B1", "B2", material_strategy="stage")
    assert official_deferral_warnings(case, settings) == [
        ("B1", case.ref("batch", "B1"),
         "这批有上一版正式计划已排的工序本次因缺料暂未安排，排出的结果只能查看、不能采用。请补齐物料后再正式排产。"),
        ("B2", case.ref("batch", "B2"),
         "这批有上一版正式计划已排的工序本次因到料晚于排产日期范围暂未安排，排出的结果只能查看、不能采用。"
         "请调整排产日期范围后再正式排产。")]
    assert adoption_refusals(case, settings, "mixed-deferral-v2") == refused_scope(
        f"上一版正式计划已排的 2 道工序本次{_BOTH_CAUSES}暂未安排", _BOTH_STEPS)

    extended = case.settings("B1", "B2", material_strategy="stage", end_date="2026-10-03")
    assert adoption_refusals(case, extended, "mixed-deferral-v3") == refused_scope(
        "上一版正式计划已排的 1 道工序本次因缺料暂未安排", "补齐物料")
