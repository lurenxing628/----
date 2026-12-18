"""运行归档（``ProductionFactsCapture.scoped_archive``）里的五张版本表只装基线正式版自己的那一份：排程行、批次头与
待料工序就是这一版的版本归档，头行与撤出登记按版本切片；每张表逐行按库里 rowid 序、逐列按声明列序保存原始存储值。
没有基线时五张都是声明列的空表。

场景：v1 排了 B1、B2；v2 排 B1、B2，B3 整批待料；之后经公开撤出命令把 B1 从当前正式版 v2 撤出。捕获按建稿读法
同时绑定 v1、v2 两版闭包，归档只能留 v2 的行。
"""

from contextlib import nullcontext
from datetime import date, datetime

from core.infrastructure.schema_declaration import declared_tables
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    resolve_active_scope,
    scope_at_version,
)
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import withdraw_batch
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401

VERSION_TABLES = (
    "ScheduleHistory", "Schedule", "ScheduleVersionBatches", "ScheduleDeferredOperations", "ScheduleBatchWithdrawals",
)


def _adopt(case, key, *batches, state, **settings):
    accepted = case.accept(key="archive-version-run-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == state, run
    adopter = service(case.conn)
    checked = adopter.preview(run["candidates"][0]["candidate_ref"])
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(run["candidates"][0]["candidate_ref"], checked["write_context"]["write_token"],
                            "archive-version-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _wait_for_material(case, batch_id, op_id):
    """经生产物料服务给 ``batch_id`` 的工序登记一笔未到的物料：整批待料。"""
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


def _stored_rows(conn, name, version):
    """一张版本表在库里的原始存储值：直接按声明列序、rowid 序读库，只取 ``version`` 这一版。"""
    select = ", ".join('"' + column + '"' for column in declared_tables()[name].columns)
    return [list(row) for row in conn.execute(
        "SELECT " + select + ' FROM "' + name + '" WHERE version=? ORDER BY rowid', (version,))]


def test_run_archive_keeps_exactly_the_baseline_version_tables_in_storage_order(candidate_case):
    case = candidate_case
    case.batch("B2")
    case.operation("B2")
    case.batch("B3")
    waiting = case.operation("B3")
    case.conn.commit()
    assert _adopt(case, "v1", "B1", "B2", state="complete") == 1
    _wait_for_material(case, "B3", waiting)
    assert _adopt(case, "v2", "B1", "B2", "B3", state="partial", material_strategy="stage") == 2
    withdraw_batch(case.conn, "B1")
    case.conn.commit()

    batch_refs = [case.ref("batch", code) for code in ("B2", "B3")]
    capture = ProductionFactsCapture(case.conn)
    head = WorkbenchActiveScopeRepository(case.conn).latest_official_head()
    capture.bind_scope(scope_at_version(case.conn, head, batch_refs=batch_refs, extra_versions=(1,)))
    archive = capture.scoped_archive(capture.prepare_scoped_archive(batch_refs, baseline_version=2, busy_operations={}))

    declared = declared_tables()
    expected = {name: _stored_rows(case.conn, name, 2) for name in VERSION_TABLES}
    # 场景确有内容：v2 的头行、B1/B2 的排程行、三批批次头、B3 的待料工序与 B1 的撤出登记；捕获里同时有 v1 的行。
    assert [len(expected[name]) for name in VERSION_TABLES] == [1, 2, 3, 1, 1]
    assert {row["version"] for row in capture.table("Schedule")} == {1, 2}
    for name in VERSION_TABLES:
        assert archive["columns"][name] == list(declared[name].columns), name
        assert archive["tables"][name] == expected[name], name


def test_run_archive_without_baseline_keeps_empty_version_tables(candidate_case):
    case = candidate_case
    batch_refs = [case.ref("batch", "B1")]
    capture = ProductionFactsCapture(case.conn)
    capture.bind_scope(resolve_active_scope(case.conn, batch_refs=batch_refs))
    archive = capture.scoped_archive(capture.prepare_scoped_archive(batch_refs, baseline_version=None, busy_operations={}))

    declared = declared_tables()
    for name in VERSION_TABLES:
        assert archive["columns"][name] == list(declared[name].columns), name
        assert archive["tables"][name] == [], name
