"""当前在用底盘（铁律②）与版本自有归档（铁律①）隔离：排产检查、受理、排产计算与候选采用只按最新正式版的在用底盘
认“上一版正式计划仍在用的批次与工序”。

正式版 v1 排了 B1（未开工）与 B2。之后 B1 从 v1 撤出、撤出后删除、或删除后用同一批号重建：底盘只剩 B2，B1 在 v1
里的排程行不再要求新计划覆盖，重建的新 B1 是一批新批次，不顶替 v1 的 B1。整批待料、没有排程行的批次仍在底盘里，
再次勾选不算已结案退出，不勾选也不要求覆盖。

撤出、删除与同号重建都走公开批次命令：在当前正式计划里的批次要先撤出才能删除。
"""

import json
from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY
from core.models.workbench_run_baseline import RunCandidateBaselineScope
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.preferences import SchedulingPreferencesService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.system_config_repo import SystemConfigRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401


def _candidate(case, key, *batches, state="complete", **settings):
    accepted = case.accept(key="chassis-run-request-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == state, run
    return run["candidates"][0]["candidate_ref"]


def _adopt(case, key, ref):
    adopter = service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(ref, checked["write_context"]["write_token"], "chassis-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _preflight(case, *batches, **settings):
    return project_preflight_public_data(PreflightService(case.conn).evaluate_input(
        case.settings(*batches, **settings),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ))


def _chassis(case, version):
    return ProductionFactsCapture(case.conn).active_chassis_scope(version)


def _plan_operations(case, version):
    return {row[0] for row in case.conn.execute("SELECT op_id FROM Schedule WHERE version=?", (version,))}


def _withdraw_b1(case):
    """把 B1 从当前正式版 v1 撤出。"""
    withdraw_batch(case.conn, "B1")


def _delete_b1(case):
    """B1 在当前正式计划里：先撤出，再删除。"""
    _withdraw_b1(case)
    delete_batch(case.conn, "B1")


def _rebuild_b1(case):
    """撤出并删除 B1 后用同一批号重建一批。"""
    _delete_b1(case)
    case.batch("B1")
    return case.operation("B1")


@pytest.fixture(name="published")
def published(candidate_case):
    """正式版 v1：B1（未开工）与 B2 都排进计划。"""
    case = candidate_case
    case.batch("B2")
    op_b2 = case.operation("B2")
    case.conn.commit()
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1", "B2"))
    assert v1["version"] == 1
    assert _plan_operations(case, 1) == {case.op_id, op_b2}
    assert _chassis(case, 1).batch_ids == {"B1", "B2"}
    return case, op_b2


@pytest.mark.parametrize("change", [_delete_b1, _withdraw_b1, _rebuild_b1])
def test_b2_runs_and_adopts_over_the_chassis_that_dropped_b1(published, change):
    case, op_b2 = published
    change(case)
    case.conn.commit()
    chassis = _chassis(case, 1)
    assert chassis.batch_ids == {"B2"}
    assert set(chassis.plan_rows) == {op_b2}
    # v1 自己的排程行原样留在版本归档里，回看 v1 照旧有 B1。
    assert _plan_operations(case, 1) == {case.op_id, op_b2}

    data = _preflight(case, "B2", start_date="2026-09-11")
    assert data["blockers"] == [], data["blockers"]
    v2 = _adopt(case, "v2", _candidate(case, "v2", "B2", start_date="2026-09-11"))
    assert _plan_operations(case, v2["version"]) == {op_b2}
    assert _chassis(case, v2["version"]).batch_ids == {"B2"}


def test_b1_withdrawn_from_v1_selected_again_with_b2_runs_and_adopts(published):
    """v1 撤出 B1 后再勾 B1 与 B2：B1 不在 v1 的在用底盘里，受理时不再要求它沿用 v1 的任务，排产、对照与采用照常走通，
    v1 里 B1 的排程行仍留在对照里作历史背景。"""
    case, op_b2 = published
    _withdraw_b1(case)
    case.conn.commit()
    assert _chassis(case, 1).batch_ids == {"B2"}
    data = _preflight(case, "B1", "B2", start_date="2026-09-11")
    assert data["blockers"] == [], data["blockers"]
    ref = _candidate(case, "reselect-v2", "B1", "B2", start_date="2026-09-11")

    comparison, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(ref), bind_snapshot=lambda scope, state: state, continuation=False)
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)).fetchone()[0]
    b1_row = next(row for row in comparison["comparisons"] if row["operation_ref"] == b1_ref)
    assert b1_row["candidate"] is not None and b1_row["baseline_segment"] is not None

    v2 = _adopt(case, "reselect-v2", ref)
    assert _plan_operations(case, v2["version"]) == {case.op_id, op_b2}
    assert _chassis(case, v2["version"]).batch_ids == {"B1", "B2"}


def test_rebuilt_b1_is_a_new_batch_not_the_one_v1_arranged(published):
    case, op_b2 = published
    rebuilt = _rebuild_b1(case)
    case.conn.commit()
    assert rebuilt not in _chassis(case, 1).plan_rows
    data = _preflight(case, "B1", "B2", start_date="2026-09-11")
    assert data["blockers"] == [], data["blockers"]
    statuses = {row["operation_ref"]: row["status"] for row in data["tasks"]}
    rebuilt_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(rebuilt),)).fetchone()[0]
    assert statuses[rebuilt_ref] == "eligible"
    v2 = _adopt(case, "rebuilt-v2", _candidate(case, "rebuilt-v2", "B1", "B2", start_date="2026-09-11"))
    assert _plan_operations(case, v2["version"]) == {rebuilt, op_b2}


def _wait_for_material(case, batch_id, op_id):
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    operation_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", batch_id)
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": operation_ref, "arrivals": []}]}))


def test_whole_batch_deferred_in_the_chassis_is_neither_exited_nor_required(candidate_case):
    case = candidate_case
    case.batch("B3")
    waiting = case.operation("B3")
    case.conn.commit()
    _wait_for_material(case, "B3", waiting)
    # B3 整批待料：排产结果是部分结果，v1 没有 B3 的排程行，但 B3 仍是 v1 的批次，属于在用底盘。
    v1 = _adopt(case, "deferred-v1", _candidate(case, "deferred-v1", "B1", "B3", state="partial",
                                                  material_strategy="stage"))
    assert _plan_operations(case, v1["version"]) == {case.op_id}
    chassis = _chassis(case, v1["version"])
    assert chassis.batch_ids == {"B1", "B3"}
    assert set(chassis.plan_rows) == {case.op_id}

    # 再勾 B3：它没有完工，不算结案退出，照常按待料暂缓。
    data = _preflight(case, "B1", "B3", start_date="2026-09-11", material_strategy="stage")
    assert [item for item in data["blockers"] if item["code"] == "batch_already_closed_out"] == []
    # 不勾 B3：B3 仍在 v1 在用底盘里会被自动带入；按工序齐套重排时 B3 仍保留为待料，v2 照常采用且底盘仍含 B3。
    auto_data = _preflight(case, "B1", start_date="2026-09-11", material_strategy="stage")
    assert auto_data["blockers"] == []
    assert case.ref("batch", "B3") in auto_data["chassis_batch_refs"]
    v2 = _adopt(
        case,
        "deferred-v2",
        _candidate(case, "deferred-v2", "B1", state="partial", start_date="2026-09-11", material_strategy="stage"),
    )
    assert _plan_operations(case, v2["version"]) == {case.op_id}
    assert _chassis(case, v2["version"]).batch_ids == {"B1", "B3"}


def test_preferences_exclude_chassis_and_prune_atomically_on_adopt_and_withdraw(published):
    """偏好只持久化底盘外手选增补；采用入计与撤出在同事务自动清理偏好中的对应批次，撤出后再主动勾选保存照常生效。"""
    case, _ = published
    case.batch("B3")
    case.operation("B3")
    case.batch("B4")
    case.operation("B4")
    case.conn.commit()
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    b3_ref, b4_ref = case.ref("batch", "B3"), case.ref("batch", "B4")
    prefs = SchedulingPreferencesService(case.conn)
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)

    snap0, _ = prefs.snapshot()
    assert snap0["input"] is None
    assert snap0["chassis_batch_refs"] == sorted([b1_ref, b2_ref])

    # 1) 保存偏好时若夹带已在用底盘批次 B1/B2，服务端只将底盘外纯手选增补 B3/B4 落库并返回。
    saved = prefs.save(
        case.settings("B1", "B2", "B3", "B4"),
        request_key="pref-strip-chassis-0001",
        admit_context=lambda *_args: noop,
    )
    assert saved["result"] == "committed"
    assert saved["data"]["input"]["batch_refs"] == sorted([b3_ref, b4_ref])
    stored = json.loads(SystemConfigRepository(case.conn).get_value(SCHEDULING_PREFERENCES_KEY))
    assert stored["input"]["batch_refs"] == sorted([b3_ref, b4_ref])

    # 2) 采用含 B3 的新正式版 v2：同事务把晋升底盘的 B3 从偏好剔除，保留未入计的 B4。
    v2 = _adopt(case, "prune-on-adopt-v2", _candidate(case, "prune-on-adopt-v2", "B3", start_date="2026-09-11"))
    assert v2["version"] == 2
    snap_after_adopt, _ = prefs.snapshot()
    assert snap_after_adopt["chassis_batch_refs"] == sorted([b1_ref, b2_ref, b3_ref])
    assert snap_after_adopt["input"]["batch_refs"] == [b4_ref]
    stored_after_adopt = json.loads(SystemConfigRepository(case.conn).get_value(SCHEDULING_PREFERENCES_KEY))
    assert stored_after_adopt["input"]["batch_refs"] == [b4_ref]

    # 3) 撤出 B1：即使历史偏好里曾残留 B1，撤出同事务立即清理 B1，下次恢复绝不自动带回。
    legacy_with_b1 = {**stored_after_adopt["input"], "batch_refs": sorted([b1_ref, b4_ref])}
    SystemConfigRepository(case.conn).set(
        SCHEDULING_PREFERENCES_KEY, json.dumps({"version": 1, "input": legacy_with_b1})
    )
    case.conn.commit()
    # snapshot 读时也会剥离仍在底盘内的 B1。
    assert prefs.snapshot()[0]["input"]["batch_refs"] == [b4_ref]
    withdraw_batch(case.conn, "B1")
    case.conn.commit()
    snap_after_withdraw, _ = prefs.snapshot()
    assert b1_ref not in snap_after_withdraw["chassis_batch_refs"]
    assert snap_after_withdraw["input"]["batch_refs"] == [b4_ref]
    stored_after_withdraw = json.loads(SystemConfigRepository(case.conn).get_value(SCHEDULING_PREFERENCES_KEY))
    assert stored_after_withdraw["input"]["batch_refs"] == [b4_ref]

    # 4) 撤出后用户再次主动勾选 B1 并保存：因 B1 已不在底盘内，作为新手选增补照常落库生效。
    reselected = prefs.save(
        case.settings("B1", "B4", start_date="2026-09-11"),
        request_key="pref-reselect-withdrawn-0001",
        admit_context=lambda *_args: noop,
    )
    assert reselected["result"] == "committed"
    assert reselected["data"]["input"]["batch_refs"] == sorted([b1_ref, b4_ref])
    assert prefs.snapshot()[0]["input"]["batch_refs"] == sorted([b1_ref, b4_ref])
