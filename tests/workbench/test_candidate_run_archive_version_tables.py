"""运行归档（``ProductionFactsCapture.scoped_archive``）里的七张版本表（含 ``ScheduleFrozenSegments``、
``ScheduleVersionRelations``，不含纯展示关键链表 ``ScheduleCriticalChain``）只装基线正式版自己的那一份：
排程行、批次头、待料工序、冻结分段与前驱关系就是这一版的版本归档，头行与撤出登记按版本切片；每张表逐行按库里
rowid 序、逐列按声明列序保存原始存储值。没有基线时七张都是声明列的空表。

场景：v1 排了 B1、B2；对 B2 首道工序报工后采用 v2（v2 冻结 1 段）；再对 B2 第二道工序报工并令 B3 整批待料后
采用 v3（v3 冻结 2 段，与 v2 内容不同）；随后经公开撤出命令把 B1 从当前正式版 v3 撤出。捕获按建稿读法同时绑定
v2、v3 两版闭包，归档只能留 v3 的行（含非空且绝不混入 v2 的 ``ScheduleFrozenSegments``）。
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
    "ScheduleHistory",
    "Schedule",
    "ScheduleVersionBatches",
    "ScheduleDeferredOperations",
    "ScheduleBatchWithdrawals",
    "ScheduleFrozenSegments",
    "ScheduleVersionRelations",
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
    b2_op1 = case.operation("B2", seq=1)
    b2_op2 = case.operation("B2", seq=2)
    case.operation("B2", seq=3)
    case.batch("B3")
    waiting = case.operation("B3")
    case.conn.commit()
    assert _adopt(case, "v1", "B1", "B2", state="complete") == 1
    first_report = case.command(
        "create",
        case.task(1, b2_op1),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert first_report["result"] == "committed", first_report
    assert _adopt(case, "v2", "B1", "B2", state="complete") == 2
    second_report = case.command(
        "create",
        case.task(2, b2_op2),
        case.values(
            3,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert second_report["result"] == "committed", second_report
    _wait_for_material(case, "B3", waiting)
    assert _adopt(case, "v3", "B1", "B2", "B3", state="partial", material_strategy="stage") == 3
    withdraw_batch(case.conn, "B1")
    case.conn.commit()

    batch_refs = [case.ref("batch", code) for code in ("B2", "B3")]
    capture = ProductionFactsCapture(case.conn)
    head = WorkbenchActiveScopeRepository(case.conn).latest_official_head()
    capture.bind_scope(scope_at_version(case.conn, head, batch_refs=batch_refs, extra_versions=(2,)))
    archive = capture.scoped_archive(capture.prepare_scoped_archive(batch_refs, baseline_version=3, busy_operations={}))

    declared = declared_tables()
    v2_frozen = _stored_rows(case.conn, "ScheduleFrozenSegments", 2)
    expected = {name: _stored_rows(case.conn, name, 3) for name in VERSION_TABLES}
    # 场景七张版本表全部非空：v3 的头行、B1/B2 四条排程行、三批批次头、B3 待料工序、B1 撤出登记、2 条冻结段与 1 行前驱关系；
    # 关键链（ScheduleCriticalChain）属纯展示数据，不进运行归档；捕获同时包含 v2（1 条冻结段）与 v3（2 条冻结段）的行。
    assert len(v2_frozen) == 1
    assert expected["ScheduleFrozenSegments"] != v2_frozen
    assert [len(expected[name]) for name in VERSION_TABLES] == [1, 4, 3, 1, 1, 2, 1]
    assert "ScheduleCriticalChain" not in archive["tables"]
    assert {row["version"] for row in capture.table("Schedule")} == {2, 3}
    assert {row["version"] for row in capture.table("ScheduleFrozenSegments")} == {2, 3}
    for name in VERSION_TABLES:
        assert archive["columns"][name] == list(declared[name].columns), name
        assert archive["tables"][name] == expected[name], name
    assert {row[0] for row in archive["tables"]["ScheduleFrozenSegments"]} == {3}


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
