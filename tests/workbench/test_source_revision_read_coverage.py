"""Calibration, report and trial catalog snapshots bind the source revisions of exactly the tables their reads touch;
the process catalog, which binds the shared op type dictionary, expires only on that dictionary's own changes.

Which table columns a read touches is observed with SQLite's authorizer while the production routes run; which source
key each table advances is read from the installed revision triggers, so both sides come from the real database.
"""

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
from flask import Blueprint, Flask, g

from core.errors import ValidationError
from core.models.workbench_resource_file import (
    READONLY as RESOURCE_FILE_READONLY,
)
from core.models.workbench_resource_file import (
    WRITABLE as RESOURCE_FILE_WRITABLE,
)
from core.models.workbench_resource_input import normalize_resource_input
from core.services.workbench.facts.source_revisions import (
    ACTUAL_GANTT_SOURCE_KEYS,
    ARCHIVED_FIELD_SOURCE_KEYS,
    BATCH_SOURCE_KEYS,
    CALIBRATION_SOURCE_KEYS,
    DASHBOARD_SOURCE_KEYS,
    EXECUTION_SOURCE_KEYS,
    MATERIAL_SOURCE_KEYS,
    OUTSOURCING_SOURCE_KEYS,
    PLAN_CATALOG_SOURCE_KEYS,
    PLAN_SOURCE_KEYS,
    PREFLIGHT_SOURCE_KEYS,
    REPORT_SOURCE_KEYS,
    RESOURCE_RELATION_SOURCE_KEYS_BY_RELATION,
    RESOURCE_SOURCE_KEYS_BY_KIND,
    TRIAL_CATALOG_SOURCE_KEYS,
    TRIAL_SOURCE_KEYS,
    dashboard_analysis_source_keys,
    read_resource_source_revisions,
    read_source_revisions,
)
from core.services.workbench.report.catalog import CATALOG_SOURCE_KEYS
from core.shared.local_datetime import datetime_to_us
from data.repositories.system_config_repo import SystemConfigRepository
from tests.workbench import trial_support
from tests.workbench.execution_ledger_support import END, NOW, START, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.template_lineage_support import completed, create
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.routes.workbench.actual_gantt import register_actual_gantt_routes
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.calibration import register_calibration_routes
from web.routes.workbench.dashboard import register_dashboard_routes
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.outsourcing import register_outsourcing_routes
from web.routes.workbench.plan_reads import register_plan_read_routes
from web.routes.workbench.preflight import register_preflight_routes
from web.routes.workbench.process_reads import register_process_read_routes
from web.routes.workbench.reports import register_report_routes
from web.routes.workbench.resource_relations import register_resource_relation_routes
from web.routes.workbench.resources import register_resource_routes
from web.routes.workbench.scheduling_jobs import register_scheduling_job_routes
from web.routes.workbench.trial import register_trial_routes
from web.runtime_host import install_wall_clock

_BUMPED_KEY = re.compile(r"WHERE source_key = '([a-z_]+)'")
_NOT_SOURCES = {"WorkbenchSourceRevisions", "json_each", "visible_ops"}
# 读到却不单独绑定修订的表，以及替它兜住变化的已绑定键：身份表的行只由各自主表的触发器维护，身份变化在同一语句里
# 推进主表修订；报工的回执与修订、撤销记录在同一条命令里提交，随台账修订一起推进。
_REPORT_COVERED = {"WorkbenchEntityRefs": ("batches", "machines", "operators"),
                   "WorkbenchCommandReceipts": ("execution_ledger",)}
_CALIBRATION_COVERED = {
    "WorkbenchEntityRefs": ("parts", "part_operations"),
    "WorkbenchCommandReceipts": ("execution_ledger",),
}


_PLAN_SOURCE_REF_COLUMNS = frozenset({"ref", "source_key", "active"})


def _plan_source_refs_covered_by_batch_operations(conn):
    """Confirm BatchOperations' wb_plan_operation_{insert,delete} triggers maintain
    WorkbenchPlanSourceRefs."""
    triggers = dict(
        conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND name IN ('wb_plan_operation_insert', 'wb_plan_operation_delete')"
        ).fetchall()
    )
    return len(triggers) == 2 and all("WorkbenchPlanSourceRefs" in sql for sql in triggers.values())


def _keys_by_table(conn):
    keys = {}
    for table, sql in conn.execute("SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'wb_src_rev_%'"):
        keys.setdefault(table, set()).update(_BUMPED_KEY.findall(sql))
    if _plan_source_refs_covered_by_batch_operations(conn):
        keys.setdefault("WorkbenchPlanSourceRefs", set()).update(keys["BatchOperations"])
    return keys


@contextmanager
def _columns_read(conn):
    """The (table, column) pairs the block's statements read."""
    reads = set()

    def authorize(action, table, column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and table and not table.startswith("sqlite_"):
            reads.add((table, column))
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    try:
        yield reads
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def _assert_binds_exactly(conn, reads, bound, covered):
    """Every table read is bound by one of its own keys or by the keys that cover it; every bound key is read."""
    keys, bound = _keys_by_table(conn), set(bound)
    read = {table for table, _column in reads} - _NOT_SOURCES
    unbound = sorted(table for table in read if not keys.get(table, set()) & bound
                     and not (table in covered and set(covered[table]) <= bound))
    assert unbound == []
    assert sorted(bound - set().union(*(keys.get(table, set()) for table in read))) == []


def _client(case, register):
    app = Flask("source-revision-read-coverage")
    install_wall_clock(app, lambda: NOW)
    app.config.update(TESTING=True, SECRET_KEY="source-revision-read-coverage")
    bp = Blueprint("source_revision_read_coverage", __name__)
    register(bp)
    app.register_blueprint(bp)

    def ensure_db():
        if "db" not in g:
            g.db = case.conn
        return g.db

    app.extensions["aps.ensure_request_db"] = ensure_db

    @app.before_request
    def database():
        ensure_db()

    return app.test_client()


def _ok(response):
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _commit(case, sql, params=()):
    case.conn.execute(sql, params)
    case.conn.commit()


def _correct_report(case, report_ref):
    report = case.report_projection(report_ref)
    case.command("correct", report.report_ref, {"remark": "Corrected after the read", "original_revision_ref": report.revision_ref,
                                                "reason": "Verified the production record", "declared_operator": "Reviewer"})


def _assert_rebinds(client, path, token, fresh, query=None):
    response = client.get(path, query_string={**(query or {}), "snapshot_ref": token})
    if fresh:
        assert response.status_code == 200, response.get_json()
    else:
        assert (response.status_code, response.get_json()["error"]["code"]) == (409, "snapshot_stale")


# ---- 工时校准 ----

def _calibration_case(lineage_case):
    case = lineage_case
    case.ids, case.reports = completed(case, [1, 2, 3, 4, 5])
    return case, _client(case, register_calibration_routes)


def test_calibration_list_detail_and_export_bind_exactly_the_tables_they_read(lineage_case):
    case, client = _calibration_case(lineage_case)
    with _columns_read(case.conn) as reads:
        listing = _ok(client.get("/api/workbench/v1/calibration"))
        token = listing["meta"]["snapshot_ref"]
        (suggestion,) = [row for row in listing["data"]["items"] if row["status"] == "suggested"]
        _ok(client.get("/api/workbench/v1/calibration/" + suggestion["suggestion_ref"], query_string={"snapshot_ref": token}))
        exported = client.get("/api/workbench/v1/calibration/export", query_string={"snapshot_ref": token, "format": "csv"})
        assert exported.status_code == 200
    _assert_binds_exactly(case.conn, reads, CALIBRATION_SOURCE_KEYS, _CALIBRATION_COVERED)


_CALIBRATION_CHANGES = {
    # 校准不对照计划，也不读工种、设备、物料：这些改动不让读票过期。
    "official_plan_published": (True, lambda case: case.plan(3, case.ids)),
    "op_type_renamed": (True, lambda case: _commit(case, "UPDATE OpTypes SET name='Turning renamed' WHERE op_type_id='T1'")),
    "machine_capability_added": (True, lambda case: (
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')"),
        _commit(case, "INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')"))),
    "material_added": (True, lambda case: _commit(case, "INSERT INTO Materials(material_id,name) VALUES ('MAT','Steel')")),
    # 模板、批次工序与报工都是校准的来源：改了读票必过期。
    "template_hours_changed": (False, lambda case: _commit(
        case, "UPDATE PartOperations SET unit_us=7200000000 WHERE id=?", (case.template_id,))),
    "batch_operation_copied": (False, lambda case: create(case, "LATE-COPY")),
    "production_report_corrected": (False, lambda case: _correct_report(case, case.reports[0]["report_ref"])),
}


@pytest.mark.parametrize("change", sorted(_CALIBRATION_CHANGES))
def test_calibration_snapshot_expires_only_when_its_sources_change(lineage_case, change):
    case, client = _calibration_case(lineage_case)
    token = _ok(client.get("/api/workbench/v1/calibration"))["meta"]["snapshot_ref"]
    fresh, apply = _CALIBRATION_CHANGES[change]
    apply(case)
    _assert_rebinds(client, "/api/workbench/v1/calibration", token, fresh)


# ---- 现场分析与报表目录 ----

_PERIODS = '[{"start":"08:00","end":"16:00","day_offset":0}]'


def _report_case(ledger_case, *, downtime=True):
    """The plan's machine has a downtime (unless ``downtime`` is false), its operator a personal day and a shift;
    the plan's operation is reported complete (its whole batch of 10) on file."""
    case, conn = ledger_case, ledger_case.conn
    low, high = datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11))
    conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id='B1'")
    if downtime:
        conn.execute("INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
                     "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 11:00:00',?,?,'maintenance','active')", (low, high))
    conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
                 "VALUES ('2026-09-09','workday',10000,'yes','yes',?)", (_PERIODS,))
    conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,"
                 "periods_json) VALUES ('O1','2026-09-08','workday',10000,'yes','yes',?)", (_PERIODS,))
    conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('SP','Day shift','2026-09-01',1)")
    conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) VALUES ('SP',0,0,?)",
                 (_PERIODS,))
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id,skills_declared) VALUES ('O1','SP',0)")
    conn.commit()
    case.report_ref = case.command("create", case.task(1, case.op_id), case.values(10))["data"]["rows"][0]["report_ref"]
    return case, _client(case, register_report_routes)


def test_analytics_and_official_review_bind_exactly_the_tables_they_read(ledger_case):
    case, client = _report_case(ledger_case)
    with _columns_read(case.conn) as reads:
        listing = _ok(client.get("/api/workbench/v1/analytics"))
        operation_ref = listing["data"]["rows"][0]["operation_ref"]
        _ok(client.get("/api/workbench/v1/analytics/operations/" + operation_ref,
                       query_string={"snapshot_ref": listing["meta"]["snapshot_ref"]}))
        records = _ok(client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))
        exported = client.get("/api/workbench/v1/analytics/export", query_string={
            "topic": "records", "format": "csv", "snapshot_ref": records["meta"]["snapshot_ref"]})
        assert exported.status_code == 200
        _ok(client.get("/api/workbench/v1/reports/official-review"))
    _assert_binds_exactly(case.conn, reads, REPORT_SOURCE_KEYS, _REPORT_COVERED)


# 报表目录各自只读这些种类的身份：超期读批次，整窗占用率读设备与人员，停机影响读设备。
_CATALOG_COVERED = {"overdue": {"WorkbenchEntityRefs": ("batches",)},
                    "utilization": {"WorkbenchEntityRefs": ("machines", "operators")},
                    "downtime": {"WorkbenchEntityRefs": ("machines",)}}


# 停机影响在统计窗口里没有停机时短路跳过 Schedule（连首行探测也不做），有停机时只读停机设备上的计划区间。
@pytest.mark.parametrize("kind,downtime", (("overdue", True), ("utilization", True), ("downtime", True), ("downtime", False)))
def test_each_catalog_report_binds_exactly_the_tables_it_reads(ledger_case, kind, downtime):
    case, client = _report_case(ledger_case, downtime=downtime)
    with _columns_read(case.conn) as reads:
        _ok(client.get("/api/workbench/v1/reports/" + kind))
    expected_keys = (
        tuple(key for key in CATALOG_SOURCE_KEYS[kind] if key != "schedule_rows")
        if kind == "downtime" and not downtime
        else CATALOG_SOURCE_KEYS[kind]
    )
    if kind == "downtime" and not downtime:
        assert "Schedule" not in {table for table, _column in reads}
    _assert_binds_exactly(case.conn, reads, expected_keys, _CATALOG_COVERED[kind])


def _calendar_changed(case):
    _commit(case, "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
                  "VALUES ('2026-09-08','workday',10000,'yes','yes',?)", (_PERIODS,))


def _downtime_added(case):
    low, high = datetime_to_us(datetime(2026, 9, 9, 12)), datetime_to_us(datetime(2026, 9, 9, 13))
    _commit(case, "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
                  "VALUES ('M1','2026-09-09 12:00:00','2026-09-09 13:00:00',?,?,'tooling','active')", (low, high))


def _unscheduled_batch_op_added(case):
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_UNSCHED','P1',2)")
    _commit(
        case,
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP-UNSCHED-1','B_UNSCHED',1,'T1','Turning','internal',0,3600000000)",
    )


_REPORT_CHANGES = {
    "calendar_changed": _calendar_changed,
    "downtime_added": _downtime_added,
    "material_added": lambda case: _commit(case, "INSERT INTO Materials(material_id,name) VALUES ('MAT','Steel')"),
    "machine_renamed": lambda case: _commit(case, "UPDATE Machines SET name='Lathe renamed' WHERE machine_id='M1'"),
    "operator_renamed": lambda case: _commit(case, "UPDATE Operators SET name='Operator renamed' WHERE operator_id='O1'"),
    "batch_due_changed": lambda case: _commit(case, "UPDATE Batches SET due_date='2026-09-12' WHERE batch_id='B1'"),
    "production_report_corrected": lambda case: _correct_report(case, case.report_ref),
    "unscheduled_batch_op_added": _unscheduled_batch_op_added,
}
# 现场分析读批次、设备人员名称与报工，不读日历、停机。超期读批次交期与报工（按台账认已结案的批次），不读设备人员名称、
# 日历与停机。整窗占用率读计划行、设备人员名称、停机与日历，不读批次、批次工序与报工台账：未排产批次同步工艺（写
# BatchOperations 推进 batch_operations 修订）不让利用率读票过期。停机影响只读计划行、停机与设备名称：改人员名称、
# 改批次和未排产批次同步工艺都不让它过期。
_ANALYTICS_FRESH = {"calendar_changed": True, "downtime_added": True, "material_added": True, "machine_renamed": False,
                    "operator_renamed": False, "batch_due_changed": False, "production_report_corrected": False,
                    "unscheduled_batch_op_added": False}
_OVERDUE_FRESH = {"calendar_changed": True, "downtime_added": True, "material_added": True, "machine_renamed": True,
                  "operator_renamed": True, "batch_due_changed": False, "production_report_corrected": False,
                  "unscheduled_batch_op_added": False}
_UTILIZATION_FRESH = {"calendar_changed": False, "downtime_added": False, "material_added": True, "machine_renamed": False,
                      "operator_renamed": False, "batch_due_changed": True, "production_report_corrected": True,
                      "unscheduled_batch_op_added": True}
_DOWNTIME_FRESH = {**_UTILIZATION_FRESH, "calendar_changed": True, "operator_renamed": True}


def test_single_batch_operation_insert_update_delete_advances_batch_operations_once(ledger_case):
    """WorkbenchPlanSourceRefs has no direct wb_src_rev trigger: each BatchOperations write maintains
    WorkbenchPlanSourceRefs and advances batch_operations exactly +1."""
    case, conn = ledger_case, ledger_case.conn
    direct = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wb_src_rev_workbenchplansourcerefs_%'"
    ).fetchall()
    assert direct == []
    assert _plan_source_refs_covered_by_batch_operations(conn)

    rev0 = read_source_revisions(conn, ("batch_operations",))["batch_operations"]
    cursor = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP-SINGLE-BUMP','B1',99,'T1','Turning','internal',0,3600000000)"
    )
    op_id = cursor.lastrowid
    conn.commit()
    rev1 = read_source_revisions(conn, ("batch_operations",))["batch_operations"]
    assert rev1 - rev0 == 1

    _commit(case, "UPDATE BatchOperations SET op_code='OP-SINGLE-BUMP-2' WHERE id=?", (op_id,))
    rev2 = read_source_revisions(conn, ("batch_operations",))["batch_operations"]
    assert rev2 - rev1 == 1

    _commit(case, "DELETE FROM BatchOperations WHERE id=?", (op_id,))
    rev3 = read_source_revisions(conn, ("batch_operations",))["batch_operations"]
    assert rev3 - rev2 == 1


@pytest.mark.parametrize("path,expected", (("/api/workbench/v1/analytics", _ANALYTICS_FRESH),
                                           ("/api/workbench/v1/reports/overdue", _OVERDUE_FRESH),
                                           ("/api/workbench/v1/reports/utilization", _UTILIZATION_FRESH),
                                           ("/api/workbench/v1/reports/downtime", _DOWNTIME_FRESH)))
@pytest.mark.parametrize("change", sorted(_REPORT_CHANGES))
def test_report_snapshots_expire_only_when_their_sources_change(ledger_case, path, expected, change):
    case, client = _report_case(ledger_case)
    token = _ok(client.get(path))["meta"]["snapshot_ref"]
    _REPORT_CHANGES[change](case)
    _assert_rebinds(client, path, token, expected[change])


# ---- 试调目录 ----

# 目录带出草稿来源的计划版本号、候选序号与运行受理时间。这些连接与展示列在草稿准入前写入，之后不改不删：ScheduleHistory
# 只插入，WorkbenchRunCandidates 禁改禁删，WorkbenchRunJobs 的 run_ref、accepted_at 受理后不可改（wb_run_admission_immutable）。
# 只有读到的这些列不让来源表进入绑定；读到同表其他列（如运行状态）就必须绑定该表的修订。
_TRIAL_CATALOG_IMMUTABLE_READS = {
    ("ScheduleHistory", "plan_ref"), ("ScheduleHistory", "version"),
    ("WorkbenchRunCandidates", "candidate_ref"), ("WorkbenchRunCandidates", "run_ref"), ("WorkbenchRunCandidates", "sequence"),
    ("WorkbenchRunJobs", "run_ref"), ("WorkbenchRunJobs", "accepted_at")}


def test_trial_catalog_binds_exactly_the_tables_it_reads(trial_case):
    """Drafts and scenarios, unfiltered, by status and by source, first pages and their continuations."""
    case = trial_case
    plan_ref = trial_support.official(case)["base"]["plan_ref"]
    draft = trial_support.create(case, {"base": {"plan_ref": plan_ref}}, key="trial-catalog-official-01")
    trial_support.service(case.conn).save(draft["draft_ref"], {"name": "Catalog coverage"},
                                          draft["write_context"]["write_token"], "trial-catalog-save-00001")
    client = _client(case, register_trial_routes)
    with _columns_read(case.conn) as reads:
        queries_by_collection = {
            "drafts": ({}, {"status": "editing"}, {"base_kind": "plan_ref", "base_ref": plan_ref}),
            "scenarios": (
                {},
                {"status": "saved"},
                {"base_kind": "plan_ref", "base_ref": plan_ref},
                {"draft_ref": draft["draft_ref"]},
            ),
        }
        for collection, queries in queries_by_collection.items():
            path = "/api/workbench/v1/trial/" + collection
            for query in queries:
                listing = _ok(client.get(path, query_string={**query, "size": 1}))
                assert listing["data"]["items"], (collection, query)
                _ok(client.get(path, query_string={**query, "size": 1, "snapshot_ref": listing["meta"]["snapshot_ref"]}))
    keys = _keys_by_table(case.conn)
    read = {table for table, _column in reads - _TRIAL_CATALOG_IMMUTABLE_READS} - _NOT_SOURCES
    # 明细表与草稿、方案同属 trial_records，只比来源键会放过误读明细表，所以表集合也要逐一相等。
    assert read == {"WorkbenchTrialDrafts", "WorkbenchTrialScenarios"}
    assert {key for table in read for key in keys[table]} == set(TRIAL_CATALOG_SOURCE_KEYS)


# ---- 工艺共享字典 ----

def _op_type_ref_revision(case):
    return case.conn.execute(
        "SELECT revision FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='T1' AND active=1").fetchone()[0]


# 每项改动让 op_types 推进几次。
_PROCESS_CHANGES = {
    # 设备工种与人员技能各有来源键，工艺不读它们：工种身份行的 revision 随之递增，op_types 不推进，工艺读票不过期。
    "machine_capability_added": (0, lambda case: (
        case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')"),
        _commit(case, "INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')"))),
    "operator_skill_added": (0, lambda case: _commit(
        case, "INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")),
    # 工种改名递增工种身份行的 revision，并只由工种表推进一次 op_types，工艺读票过期。
    "op_type_renamed": (1, lambda case: _commit(case, "UPDATE OpTypes SET name='Turning renamed' WHERE op_type_id='T1'")),
}


@pytest.mark.parametrize("change", sorted(_PROCESS_CHANGES))
def test_process_catalog_expires_only_when_the_op_type_dictionary_changes(lineage_case, change):
    case, client = lineage_case, _client(lineage_case, register_process_read_routes)
    token = _ok(client.get("/api/workbench/v1/entities/part"))["meta"]["snapshot_ref"]
    op_types, ref_revision = read_source_revisions(case.conn, ("op_types",))["op_types"], _op_type_ref_revision(case)
    advances, apply = _PROCESS_CHANGES[change]
    apply(case)
    assert _op_type_ref_revision(case) > ref_revision
    assert read_source_revisions(case.conn, ("op_types",))["op_types"] - op_types == advances
    _assert_rebinds(client, "/api/workbench/v1/entities/part", token, advances == 0)


# ---- 排产受理的执行范围 ----

_WATCHED_COLUMN = re.compile(r'OLD\."([A-Za-z_]+)" IS NOT NEW\."\1"')
# 列级不可变触发器 ``BEFORE UPDATE [OF ...] ON t WHEN <析取> BEGIN SELECT RAISE(ABORT``：析取项 ``NEW.c IS NOT OLD.c``
# 一成立就中止，c 改不动；``NEW.c IS NOT OLD.c + 1`` 这类要求按规则变化的项不算。
_IMMUTABLE_GUARD = r'\bBEFORE\s+UPDATE(?:\s+OF\s+[\w\s,]+?)?\s+ON\s+"?{table}"?\s+WHEN\s+(.+?)\s+BEGIN\s+SELECT\s+RAISE\(ABORT'
_FROZEN_COLUMN = re.compile(r'\bNEW\.(\w+)\s+IS\s+NOT\s+OLD\.\1\b(?!\s*[-+*/])', re.I)
_READONLY_RESOURCE_COLUMNS = (("Machines", "machine", "team_id"), ("Operators", "operator", "team_id"))


def _immutable_columns(table, compact_sql):
    """The columns a column-level immutability trigger on ``table`` forbids changing: the ``NEW.c IS NOT OLD.c``
    disjuncts of a WHEN that is a plain disjunction (an ``AND`` would make them conditional)."""
    match = re.search(_IMMUTABLE_GUARD.format(table=re.escape(table)), compact_sql, re.I)
    if match is None or re.search(r"\bAND\b", match.group(1), re.I):
        return set()
    return set(_FROZEN_COLUMN.findall(match.group(1)))


def _preflight_watched_columns(conn, keys):
    """{table: columns} each table's ``keys`` revision triggers watch: inserts and deletes advance unconditionally,
    an update only when one of the columns its ``OLD."c" IS NOT NEW."c"`` predicate lists changes; tables guarded by
    an unconditional BEFORE UPDATE RAISE(ABORT) cannot be updated, columns a column-level BEFORE UPDATE RAISE(ABORT)
    trigger forbids changing never change on an update, and legacy read-only columns excluded from both resource form
    and file write whitelists remain unchanged on updates."""
    watched = {}
    for table, name, sql in conn.execute(
            "SELECT tbl_name, name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'wb_src_rev_%'"):
        if not set(_BUMPED_KEY.findall(sql)) & set(keys):
            continue
        columns = watched.setdefault(table, set())
        if name.endswith("_update"):
            columns.update(_WATCHED_COLUMN.findall(sql))
    for table, sql in conn.execute("SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger'"):
        if table not in watched or not sql:
            continue
        compact = " ".join(sql.split())
        if re.search(rf'\bBEFORE\s+UPDATE\s+ON\s+"?{re.escape(table)}"?\s+BEGIN\s+SELECT\s+RAISE\(ABORT', compact, re.I):
            watched[table].update(row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall())
        else:
            watched[table].update(_immutable_columns(table, compact))
    for table, kind, column in _READONLY_RESOURCE_COLUMNS:
        if table in watched and "team_code" in RESOURCE_FILE_READONLY[kind] and not (
            {"team_code", column} & set(RESOURCE_FILE_WRITABLE[kind])
        ):
            watched[table].add(column)
    if "BatchOperations" in watched and _plan_source_refs_covered_by_batch_operations(conn):
        watched.setdefault("WorkbenchPlanSourceRefs", set()).update(_PLAN_SOURCE_REF_COLUMNS)
    return watched


def test_update_revision_triggers_watch_exactly_the_columns_an_update_can_change(ledger_case):
    """A source table with a column-level BEFORE UPDATE RAISE(ABORT) trigger has its AFTER UPDATE revision predicate
    list exactly its other columns: none it forbids changing, every one an update can change."""
    triggers = ledger_case.conn.execute("SELECT tbl_name, name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
    frozen = {}
    for table, _name, sql in triggers:
        frozen.setdefault(table, set()).update(_immutable_columns(table, " ".join(sql.split())))
    watched, changeable = {}, {}
    for table, name, sql in triggers:
        if name.startswith("wb_src_rev_") and name.endswith("_update") and frozen[table]:
            watched[table] = set(_WATCHED_COLUMN.findall(sql))
            columns = {row[1] for row in ledger_case.conn.execute(f'PRAGMA table_info("{table}")')}
            changeable[table] = columns - frozen[table]
    assert watched == changeable
    assert set(watched) >= {"OperationExecutionPauses", "WorkbenchOutsourcingReceipts", "WorkbenchProductionReports",
                            "WorkbenchDashboardStates", "WorkbenchTemplateLineageOrigins"}


def test_source_revision_triggers_omit_unreachable_events_on_immutable_tables(ledger_case):
    """Unconditional BEFORE UPDATE/DELETE RAISE(ABORT) tables never register dead AFTER UPDATE/DELETE revision triggers."""
    conn = ledger_case.conn
    triggers = conn.execute("SELECT tbl_name, name, sql FROM sqlite_master WHERE type='trigger'").fetchall()
    unconditional_blocked = set()
    rev_events = set()
    for table, name, sql in triggers:
        compact = " ".join(sql.split())
        match = re.search(
            r'\bBEFORE\s+(UPDATE|DELETE)\s+ON\s+"?([A-Za-z0-9_]+)"?\s+BEGIN\s+SELECT\s+RAISE\(ABORT',
            compact,
            re.I,
        )
        if match:
            unconditional_blocked.add((match.group(2), match.group(1).lower()))
        if name.startswith("wb_src_rev_"):
            for suffix in ("_insert", "_update", "_delete"):
                if name.endswith(suffix):
                    rev_events.add((table, suffix[1:]))
    assert sorted(rev_events & unconditional_blocked) == []


def test_admitted_execution_scope_reads_only_what_preflight_revisions_watch(ledger_case):
    """候选采用在全部 ``PREFLIGHT_SOURCE_KEYS`` 修订仍匹配时直接恢复受理归档的执行投影（与 worker 同一路径），
    不再重读报工台账比对：这要求受理时构造这份执行范围读到的每张表、每一列都由这些修订的触发器监听。

    受理的执行范围是所选批次与上一版正式计划所涉批次的整批结案闭包，加上闭包外仍有报工伸进排产起日之后的非外协
    工序；这里让三类工序都出现（闭包内有更正、有撤销，闭包外有报工），在授权器下真实构造一次。
    """
    from core.services.execution.ledger_reader import project_loaded_fact_map
    from core.services.workbench.facts.plan_closeout import closeout_scope
    from core.services.workbench.facts.production_capture import resolve_active_scope
    from core.services.workbench.run.jobs_facts import materialize_closure, run_execution_projections
    from core.services.workbench.run.preflight_facts import LivePreflightFacts

    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',2),('B3','P1',3)")
    selected_op, outside_op = case.op("OP2", batch="B2"), case.op("OP3", batch="B3")
    conn.commit()
    case.plan(2, [case.op_id, outside_op])
    first = case.command("create", case.task(2, case.op_id), case.values(1))["data"]["rows"][0]
    _correct_report(case, first["report_ref"])
    second = case.command("create", case.task(2, case.op_id), case.values(
        0, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T12:00:00"))["data"]["rows"][0]
    case.command("report_void", second["report_ref"], {"original_revision_ref": second["revision_ref"],
                 "reason": "Duplicate empty report", "declared_operator": "Foreman"})
    # B3 在第 2 版窗口（2026-09-09）完整报完工 3 件，随后在第 3 版（2026-09-10 起）合法整批结案退出正式计划；
    # 再回拨查询起点到 2026-09-09，使 B3 的报工经闭包外报工路径合法命中。
    case.command("create", case.task(2, outside_op), case.values(3))
    case.plan(3, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    batch_refs = [case.ref("batch", "B2")]
    with _columns_read(conn) as reads:
        # 与排产检查同序（``PreflightService.load`` → ``evaluate_preflight``）：读事务里读出闭包的原始台账事实，
        # 读事务封存后再投影、补范围外报工。
        with LivePreflightFacts.open(conn) as facts:
            scope = facts.bind_scope(resolve_active_scope(conn, batch_refs=batch_refs))
            chassis = facts.active_chassis_scope(scope.latest_version or 0)
            closeout_by_batch = closeout_scope(facts.tables["BatchOperations"], {"B2"}, chassis.batch_ids)
            loaded = materialize_closure(facts, closeout_by_batch)
        closure = project_loaded_fact_map(loaded)
        admitted = run_execution_projections(datetime(2026, 9, 9), closure, facts=facts)
    refs = {op_id: conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 "
                                "AND source_key=?", (str(op_id),)).fetchone()[0]
            for op_id in (case.op_id, selected_op, outside_op)}
    assert sorted(admitted.by_ref) == sorted(refs.values())
    # 事实所有者按有序编号交出同一 plan_identity 的执行范围：闭包里已投影的工序补范围外报工时直接复用，不再投影第二次，
    # 交出过的闭包也不被改写。
    assert list(admitted.by_ref) == sorted(admitted.by_ref) and admitted.plan_identity == closure.plan_identity
    assert sorted(closure.by_ref) == sorted((refs[case.op_id], refs[selected_op]))
    assert all(admitted.by_ref[ref] is projection for ref, projection in closure.by_ref.items())
    by_ref = admitted.by_ref
    assert [report.report_ref for report in by_ref[refs[case.op_id]].reports] == [first["report_ref"]]
    assert by_ref[refs[outside_op]].execution_state == "complete"
    watched = _preflight_watched_columns(conn, PREFLIGHT_SOURCE_KEYS)
    for _table, kind, column in _READONLY_RESOURCE_COLUMNS:
        for rejected in (column, "team_code"):
            with pytest.raises(ValidationError):
                normalize_resource_input(kind, "update", {"fields": {rejected: "T1"}})
    read = {(table, column) for table, column in reads if table not in _NOT_SOURCES}
    # 不落在具体列上的读取（按 rowid 排序的 ROWID、只看行是否存在的空列名）只随增删变化，增删无条件推进修订。
    unwatched = sorted((table, column) for table, column in read
                       if table not in watched or (column not in ("", "ROWID") and column not in watched[table]))
    assert unwatched == []
    # 只读投影不读台账时钟：它只在排产侧适配执行事实时才读。
    assert {"WorkbenchProductionReports", "WorkbenchPlanSourceRefs",
            "Schedule", "BatchOperations"} <= {table for table, _column in read}


# ---- 工种关联查询 ----

_RESOURCE_RELATION_COVERED_BY_RELATION = {
    "machines": {"WorkbenchEntityRefs": ("machines",)},
    "operators": {"WorkbenchEntityRefs": ("operators",)},
    "suppliers": {"WorkbenchEntityRefs": ("suppliers",)},
}


def _relation_case(ledger_case):
    case, conn = ledger_case, ledger_case.conn
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O2','Op2','active')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('S1','Sup1',259200000000,'active')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    conn.execute("INSERT INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('S1',NULL)")
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)", (_PERIODS,))
    conn.commit()
    op_type_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='op_type' AND entity_key='T1' AND active=1"
    ).fetchone()[0]
    return case, _client(case, register_resource_relation_routes), op_type_ref


def test_resource_relations_bind_exactly_the_tables_they_read(ledger_case):
    case, client, op_type_ref = _relation_case(ledger_case)
    path = f"/api/workbench/v1/entities/op_type/{op_type_ref}/relations"
    for relation in ("machines", "operators", "suppliers"):
        with _columns_read(case.conn) as reads:
            first = _ok(client.get(path, query_string={"relation": relation, "size": 1}))
            token = first["meta"]["snapshot_ref"]
            if first["data"]["page"]["pages"] > 1:
                _ok(client.get(path, query_string={"relation": relation, "size": 1, "page": 2, "snapshot_ref": token}))
            else:
                _ok(client.get(path, query_string={"relation": relation, "size": 1, "snapshot_ref": token}))
        _assert_binds_exactly(
            case.conn,
            reads,
            RESOURCE_RELATION_SOURCE_KEYS_BY_RELATION[relation],
            _RESOURCE_RELATION_COVERED_BY_RELATION[relation],
        )
        assert {col for table, col in reads if table == "OpTypes"} <= {"op_type_id", "category"}
        if relation == "operators":
            assert {col for table, col in reads if table == "OperatorMachine"} <= {"id", "operator_id", "machine_id"}


_RELATION_CHANGES = {
    "calendar_defaults_changed": (
        True,
        lambda case: _commit(
            case,
            "UPDATE WorkbenchCalendarDefaults SET periods_json='[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]' WHERE singleton=1",
        ),
    ),
    "operator_calendar_added": (
        True,
        lambda case: _commit(
            case,
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
            "VALUES ('O1','2026-09-10','workday',10000,'yes','yes',?)",
            (_PERIODS,),
        ),
    ),
    "machine_downtime_added": (True, _downtime_added),
    "machine_group_added": (
        True,
        lambda case: _commit(case, "INSERT INTO WorkbenchMachineGroups(group_id,name) VALUES ('MG1','Group 1')"),
    ),
    "shift_profile_added": (
        True,
        lambda case: _commit(
            case,
            "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('SP2','Night','2026-09-01',1)",
        ),
    ),
    "supplier_renamed": (
        True,
        lambda case: _commit(case, "UPDATE Suppliers SET name='Sup1 renamed' WHERE supplier_id='S1'"),
    ),
    "op_type_policy_changed": (
        True,
        lambda case: _commit(
            case,
            "INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('T1','merged') "
            "ON CONFLICT(op_type_id) DO UPDATE SET default_merge_mode='merged'",
        ),
    ),
    "operator_renamed": (
        False,
        lambda case: _commit(case, "UPDATE Operators SET name='Operator 2 renamed' WHERE operator_id='O2'"),
    ),
    "machine_renamed": (
        False,
        lambda case: _commit(case, "UPDATE Machines SET name='Lathe renamed' WHERE machine_id='M1'"),
    ),
}


@pytest.mark.parametrize("change", sorted(_RELATION_CHANGES))
def test_resource_relation_pagination_ignores_unrelated_calendar_and_shift_changes(ledger_case, change):
    case, client, op_type_ref = _relation_case(ledger_case)
    path = f"/api/workbench/v1/entities/op_type/{op_type_ref}/relations"
    first = _ok(client.get(path, query_string={"relation": "operators", "size": 1}))
    assert first["data"]["page"]["pages"] == 2
    token = first["meta"]["snapshot_ref"]
    before_ref_revision = _op_type_ref_revision(case)
    fresh, apply = _RELATION_CHANGES[change]
    apply(case)
    if change == "op_type_policy_changed":
        assert _op_type_ref_revision(case) > before_ref_revision
    _assert_rebinds(client, path, token, fresh, query={"relation": "operators", "size": 1, "page": 2})


# ---- 现场执行与实际甘特 ----

_EXECUTION_COVERED = {
    "WorkbenchEntityRefs": ("batches", "machines", "operators"),
    "WorkbenchCommandReceipts": ("execution_ledger",),
}
# 实际甘特只读设备、人员身份：批次号、零件与数量取这一版排程行冻结的列，报工只读有效行，不读修订与回执。
_ACTUAL_GANTT_COVERED = {"WorkbenchEntityRefs": ("machines", "operators")}


def _seed_execution_and_actual_gantt_case(ledger_case):
    case, conn = ledger_case, ledger_case.conn
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('S1','Sup1',172800000000,'active')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O1',1)")
    conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_CLOSED','P1',1),('B_EXT','P1',2)")
    closed_op = case.op("OP_CLOSED", batch="B_CLOSED")
    ext_op = case.op("OP_EXT", batch="B_EXT")
    conn.execute(
        "UPDATE BatchOperations SET source='external',machine_id=NULL,operator_id=NULL,supplier_id='S1',ext_us=172800000000 "
        "WHERE id=?",
        (ext_op,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO BatchExternalContexts(operation_id,part_no,sequence,template_operation_id,"
        "template_status,template_operation_ref,origin,captured_at) VALUES (?,?,?,?,?,?,?,?)",
        (ext_op, "P1", 1, 1, "active", "a" * 48, "template_copy", "2026-09-09T08:00:00"),
    )
    conn.commit()
    case.plan(2, [closed_op])
    case.command("create", case.task(2, closed_op), case.values(1))
    publish_official_plan(
        conn,
        3,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
            {"op_id": ext_op, "machine_id": None, "operator_id": None, "start_time": START, "end_time": END},
        ],
    )
    conn.commit()
    first_report = case.command("create", case.task(3, case.op_id), case.values(0))["data"]["rows"][0]
    _correct_report(case, first_report["report_ref"])
    voided = case.command(
        "create",
        case.task(3, case.op_id),
        case.values(0, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T10:30:00", effective_processing_hours=0.5),
    )["data"]["rows"][0]
    case.command(
        "report_void",
        voided["report_ref"],
        {"original_revision_ref": voided["revision_ref"], "reason": "Void duplicate", "declared_operator": "Foreman"},
    )
    plan_ref = case.plan_ref(3)
    machine_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key='M1' AND active=1"
    ).fetchone()[0]
    return case, conn, plan_ref, machine_ref


def test_field_execution_binds_exactly_the_tables_it_reads(ledger_case):
    from io import BytesIO

    import openpyxl

    case, conn, plan_ref, machine_ref = _seed_execution_and_actual_gantt_case(ledger_case)
    client = _client(case, register_execution_routes)

    # 先在授权器外取一份分次报工模板，填入合法新报工制成真实上传 XLSX。
    seed_listing = _ok(client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref}))
    tpl_resp = client.post(
        "/api/workbench/v1/execution/files/template",
        json={**seed_listing["data"]["scope"], "snapshot_ref": seed_listing["meta"]["snapshot_ref"]},
    )
    assert tpl_resp.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(tpl_resp.data))
    ws = wb.worksheets[0]
    headers = {ws.cell(1, col).value: col for col in range(1, ws.max_column + 1)}
    for row_idx in range(2, ws.max_row + 1):
        if ws.cell(row_idx, headers["批次号"]).value == "B1":
            ws.cell(row_idx, headers["本次完成数量"], 1)
            ws.cell(row_idx, headers["实际开工"], "2026-09-09 10:30")
            ws.cell(row_idx, headers["本次实际完工"], "2026-09-09 11:30")
            ws.cell(row_idx, headers["有效加工工时(h)"], 1.0)
            ws.cell(row_idx, headers["实际设备"], "M1")
            ws.cell(row_idx, headers["实际人员"], "O1")
        else:
            ws.cell(row_idx, headers["本次完成数量"], 2)
            ws.cell(row_idx, headers["实际开工"], "2026-09-09 10:30")
            ws.cell(row_idx, headers["本次实际完工"], "2026-09-10 10:30")
    upload_buf = BytesIO()
    wb.save(upload_buf)
    upload_bytes = upload_buf.getvalue()

    with _columns_read(conn) as reads:
        listed = _ok(client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref}))
        snap_ref = listed["meta"]["snapshot_ref"]
        _ok(client.post("/api/workbench/v1/execution/tasks", json={"query": "B_CLOSED"}))
        _ok(
            client.post(
                "/api/workbench/v1/execution/tasks",
                json={"plan_ref": plan_ref, "resource_type": "machine", "resource_ref": machine_ref},
            )
        )
        task_ref = next(row["task_ref"] for row in listed["data"]["tasks"] if row["batch_id"] == "B1")
        _ok(client.post(f"/api/workbench/v1/execution/tasks/{task_ref}", json={"plan_ref": plan_ref}))
        assert (
            client.post(
                "/api/workbench/v1/execution/files/template",
                json={**listed["data"]["scope"], "snapshot_ref": snap_ref},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/workbench/v1/execution/files/export",
                json={**listed["data"]["scope"], "snapshot_ref": snap_ref},
            ).status_code
            == 200
        )
        prev = _ok(
            client.post(
                "/api/workbench/v1/execution/files/preview",
                data={"file": (BytesIO(upload_bytes), "reports.xlsx")},
                content_type="multipart/form-data",
            )
        )
        assert prev["data"]["can_confirm"] is True
    _assert_binds_exactly(conn, reads, EXECUTION_SOURCE_KEYS, _EXECUTION_COVERED)


def test_archived_field_list_and_plain_export_bind_exactly_the_six_tables_they_read(ledger_case):
    """回看历史正式版本时，列表（含搜索与按设备筛选）与普通报工导出只读版本归档、工序身份、设备人员与报工台账：
    页面票恰好绑 ARCHIVED_FIELD_SOURCE_KEYS 覆盖的表。"""
    case, conn, _current, machine_ref = _seed_execution_and_actual_gantt_case(ledger_case)
    archived = case.plan_ref(2)
    client = _client(case, register_execution_routes)
    with _columns_read(conn) as reads:
        listed = _ok(client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": archived}))
        assert [row["batch_id"] for row in listed["data"]["tasks"]] == ["B_CLOSED"]
        _ok(client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": archived, "query": "B_CLOSED"}))
        _ok(client.post("/api/workbench/v1/execution/tasks",
                        json={"plan_ref": archived, "resource_type": "machine", "resource_ref": machine_ref}))
        exported = client.post("/api/workbench/v1/execution/files/export",
                               json={**listed["data"]["scope"], "snapshot_ref": listed["meta"]["snapshot_ref"]})
        assert exported.status_code == 200, exported.get_data(as_text=True)
    _assert_binds_exactly(conn, reads, ARCHIVED_FIELD_SOURCE_KEYS, _ACTUAL_GANTT_COVERED)


def test_actual_gantt_and_export_bind_exactly_their_own_tables_and_ignore_part_and_batch_edits(ledger_case):
    case, conn, plan_ref, machine_ref = _seed_execution_and_actual_gantt_case(ledger_case)
    client = _client(case, register_actual_gantt_routes)
    resource_scope = {"plan_ref": plan_ref, "resource_type": "machine", "resource_ref": machine_ref}
    with _columns_read(conn) as reads:
        gantt = _ok(client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": plan_ref}))
        filtered = _ok(client.post("/api/workbench/v1/actual-gantt", json=resource_scope))
        # 不筛资源与筛资源的 CSV 导出各走一遍。
        for scope, token in (({"plan_ref": plan_ref}, gantt["meta"]["snapshot_ref"]),
                             (resource_scope, filtered["meta"]["snapshot_ref"])):
            exported = client.post("/api/workbench/v1/actual-gantt/export",
                                   json={**scope, "snapshot_ref": token, "format": "csv"})
            assert exported.status_code == 200, exported.get_data(as_text=True)
    _assert_binds_exactly(conn, reads, ACTUAL_GANTT_SOURCE_KEYS, _ACTUAL_GANTT_COVERED)

    # 零件改名、批次改备注、新增还没有工序的批次都不影响已签发读票的续查与 CSV 导出；后两项照常推进批次修订。
    snap_ref = gantt["meta"]["snapshot_ref"]
    batches_before = read_source_revisions(conn, ("batches",))["batches"]
    for sql in ("UPDATE Parts SET part_name='Renamed Part' WHERE part_no='P1'",
                "UPDATE Batches SET remark='Changed after the read' WHERE batch_id='B1'",
                "INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_NEW','P1',3)"):
        _commit(case, sql)
        rebound = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": plan_ref, "snapshot_ref": snap_ref})
        assert rebound.status_code == 200, (sql, rebound.get_json())
        assert rebound.get_json()["meta"]["snapshot_ref"] == snap_ref
        exported = client.post(
            "/api/workbench/v1/actual-gantt/export",
            json={"plan_ref": plan_ref, "snapshot_ref": snap_ref, "format": "csv"},
        )
        assert exported.status_code == 200, (sql, exported.get_data(as_text=True))
    assert read_source_revisions(conn, ("batches",))["batches"] == batches_before + 2


def test_creating_trial_draft_does_not_invalidate_field_report_file_confirmation(trial_case):
    from io import BytesIO

    import openpyxl

    case = trial_case
    plan_ref = trial_support.official(case)["base"]["plan_ref"]
    client = _client(case, register_execution_routes)
    listed = _ok(client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref}))
    tpl = client.post(
        "/api/workbench/v1/execution/files/template",
        json={**listed["data"]["scope"], "snapshot_ref": listed["meta"]["snapshot_ref"]},
    )
    assert tpl.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(tpl.data))
    ws = wb.worksheets[0]
    headers = {ws.cell(1, col).value: col for col in range(1, ws.max_column + 1)}
    ws.cell(2, headers["本次完成数量"], 1)
    ws.cell(2, headers["实际开工"], "2026-09-09 08:00")
    ws.cell(2, headers["本次实际完工"], "2026-09-09 09:00")
    ws.cell(2, headers["有效加工工时(h)"], 1.0)
    buf = BytesIO()
    wb.save(buf)

    preview = _ok(
        client.post(
            "/api/workbench/v1/execution/files/preview",
            data={"file": (BytesIO(buf.getvalue()), "reports.xlsx")},
            content_type="multipart/form-data",
        )
    )["data"]
    assert preview["can_confirm"] is True

    before_trial_rev = read_source_revisions(case.conn, ("trial_records",))["trial_records"]
    trial_support.create(case, {"base": {"plan_ref": plan_ref}}, key="trial-draft-during-report-import")
    assert read_source_revisions(case.conn, ("trial_records",))["trial_records"] > before_trial_rev

    confirmed = client.post(
        "/api/workbench/v1/execution/files/confirm",
        json={
            "request_key": "field-confirm-after-trial-draft-001",
            "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]},
        },
    )
    assert confirmed.status_code == 200, confirmed.get_json()
    assert confirmed.get_json()["result"] == "committed"


# ---- 值班台与值班台分析 ----

_DASHBOARD_ANALYSIS_NON_MATERIAL_COVERED = {
    "WorkbenchEntityRefs": ("batches", "machines", "operators"),
    "WorkbenchCommandReceipts": ("execution_ledger",),
    "WorkbenchDashboardDowntimeRefs": ("machine_downtimes",),
}
_DASHBOARD_ANALYSIS_MATERIAL_COVERED = {
    "WorkbenchEntityRefs": ("batches", "materials", "machines", "operators"),
    "WorkbenchCommandReceipts": ("execution_ledger",),
    "WorkbenchDashboardDowntimeRefs": ("machine_downtimes",),
}


def test_dashboard_analysis_reads_are_covered_and_trial_draft_keeps_dashboard_snapshots_fresh(trial_case):
    case = trial_case
    plan_ref = trial_support.official(case)["base"]["plan_ref"]
    low, high = datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 10))
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 10:00:00',?,?,'maintenance','active')",
        (low, high),
    )
    case.conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days,status) "
        "VALUES ('SP_DASH','Day','2026-09-01',7,'active')"
    )
    case.conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('SP_DASH',0,0,'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    case.conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id,skills_declared) VALUES ('O1','SP_DASH',1)"
    )
    # 种入未排入正式计划的待排批次及其已复核物料需求与当日到料记录，覆盖 material 分区真实读表与三向事实变更。
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_DASH','Initial Steel','kg')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date) VALUES ('B_PEND','P1',5,'2026-09-12')")
    case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) "
        "VALUES ('B_PEND','MAT_DASH',10,3,'partial',5,0)"
    )
    req_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B_PEND'").fetchone()[0]
    case.conn.execute(
        "INSERT INTO BatchMaterialArrivals(requirement_id,arrival_date,quantity) VALUES (?,'2026-09-09',2)",
        (req_id,),
    )
    case.conn.commit()

    downtime_triggers = dict(
        case.conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='MachineDowntimes' "
            "AND name IN ('wb_dashboard_downtime_insert', 'wb_dashboard_downtime_update', 'wb_dashboard_downtime_delete')"
        ).fetchall()
    )
    assert len(downtime_triggers) == 3
    assert "AFTER INSERT ON MachineDowntimes" in downtime_triggers["wb_dashboard_downtime_insert"]
    assert "AFTER UPDATE ON MachineDowntimes" in downtime_triggers["wb_dashboard_downtime_update"]
    assert "AFTER DELETE ON MachineDowntimes" in downtime_triggers["wb_dashboard_downtime_delete"]
    assert all("WorkbenchDashboardDowntimeRefs" in sql for sql in downtime_triggers.values())

    assert len(PREFLIGHT_SOURCE_KEYS) == 36 and not ({"outsourcing", "dashboard_items"} & set(PREFLIGHT_SOURCE_KEYS))
    assert len(TRIAL_SOURCE_KEYS) == 38 and not ({"outsourcing", "dashboard_items"} & set(TRIAL_SOURCE_KEYS))
    assert len(DASHBOARD_SOURCE_KEYS) == 40 and "outsourcing" in DASHBOARD_SOURCE_KEYS and "dashboard_items" in DASHBOARD_SOURCE_KEYS
    assert len(dashboard_analysis_source_keys("delivery")) == 18
    assert len(dashboard_analysis_source_keys("material")) == 21
    assert not ({"run_jobs", "trial_records", "system_config"} & set(PLAN_SOURCE_KEYS))
    assert "system_config" not in PREFLIGHT_SOURCE_KEYS
    assert not ({"trial_records", "system_config"} & set(DASHBOARD_SOURCE_KEYS))
    assert not (
        {
            "run_jobs",
            "dashboard_items",
            "dashboard_handling",
            "trial_records",
            "system_config",
            "workbench_op_type_policies",
        }
        & set(dashboard_analysis_source_keys("material"))
    )

    client = _client(case, register_dashboard_routes)
    plan_client = _client(case, register_plan_read_routes)
    machine_ref = case.ref("machine", "M1")
    non_material_sections = (
        ("overview", {}),
        ("delivery", {}),
        ("timeline", {}),
        ("actual", {}),
        ("downtime", {}),
        ("pressure", {}),
        ("resource_days", {"resource_ref": machine_ref}),
    )
    with _columns_read(case.conn) as non_material_reads:
        for section, extra in non_material_sections:
            _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": section, **extra}))
    clean_non_material = {(table, col) for table, col in non_material_reads if table != "SchemaVersion"}
    assert not ({"Materials", "BatchMaterials", "BatchMaterialArrivals"} & {t for t, _ in clean_non_material})
    _assert_binds_exactly(
        case.conn,
        clean_non_material,
        dashboard_analysis_source_keys("delivery"),
        _DASHBOARD_ANALYSIS_NON_MATERIAL_COVERED,
    )

    with _columns_read(case.conn) as material_reads:
        material_initial = _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "material"}))
    clean_material = {(table, col) for table, col in material_reads if table != "SchemaVersion"}
    assert {"Materials", "BatchMaterials", "BatchMaterialArrivals"} <= {t for t, _ in clean_material}
    _assert_binds_exactly(
        case.conn,
        clean_non_material | clean_material,
        dashboard_analysis_source_keys("material"),
        _DASHBOARD_ANALYSIS_MATERIAL_COVERED,
    )

    # 真实创建试调草稿、修改 SystemConfig(auto_log_cleanup) 与修改未读表 WorkbenchOpTypePolicies 后，
    # 原独立分析读票续读均返回 200（不误报 snapshot_stale）。
    stored_keys = {
        row[0] for row in case.conn.execute("SELECT source_key FROM WorkbenchSourceRevisions").fetchall()
    }
    assert "system_config" not in stored_keys and "scheduling_preferences" not in stored_keys
    plan_first = _ok(plan_client.get(f"/api/workbench/v1/plans/{plan_ref}/workspace"))
    analysis_first = _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "delivery"}))
    dashboard_first = _ok(client.get("/api/workbench/v1/dashboard"))
    before_trial_rev = read_source_revisions(case.conn, ("trial_records",))["trial_records"]
    before_policy_rev = read_source_revisions(case.conn, ("workbench_op_type_policies",))["workbench_op_type_policies"]
    trial_support.create(case, {"base": {"plan_ref": plan_ref}}, key="trial-draft-during-dashboard-read")
    SystemConfigRepository(case.conn).set("auto_log_cleanup_enabled", "no")
    case.conn.commit()
    assert read_source_revisions(case.conn, ("trial_records",))["trial_records"] > before_trial_rev

    _assert_rebinds(plan_client, f"/api/workbench/v1/plans/{plan_ref}/workspace", plan_first["meta"]["snapshot_ref"], fresh=True)
    _assert_rebinds(
        client,
        "/api/workbench/v1/dashboard/analysis",
        analysis_first["meta"]["snapshot_ref"],
        fresh=True,
        query={"section": "delivery"},
    )
    _assert_rebinds(client, "/api/workbench/v1/dashboard", dashboard_first["meta"]["snapshot_ref"], fresh=True)

    _commit(
        case,
        "INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('T1','separate')",
    )
    assert read_source_revisions(case.conn, ("workbench_op_type_policies",))["workbench_op_type_policies"] > before_policy_rev
    _assert_rebinds(
        client,
        "/api/workbench/v1/dashboard/analysis",
        analysis_first["meta"]["snapshot_ref"],
        fresh=True,
        query={"section": "delivery"},
    )

    # 三向门禁：将“改物料名称”与“改到料数量”拆为两次独立提交并在中间重新取票，分别断言 label 变化及 available_quantity 由 5 到 10 各自独立推进 material 分区 409，其余 7 个分区旧票保持 200。
    non_material_tokens = {
        section: (
            _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": section, **extra}))["meta"]["snapshot_ref"],
            extra,
        )
        for section, extra in non_material_sections
    }
    material_token = material_initial["meta"]["snapshot_ref"]
    [init_item] = [row for row in material_initial["data"]["pending"]["items"] if row["batch_id"] == "B_PEND"]
    [init_req] = init_item["requirements"]
    assert (init_req["label"], init_req["available_quantity"]) == ("Initial Steel", 5.0)

    _commit(case, "UPDATE Materials SET name='Updated Alloy Steel' WHERE material_id='MAT_DASH'")
    _assert_rebinds(
        client,
        "/api/workbench/v1/dashboard/analysis",
        material_token,
        fresh=False,
        query={"section": "material"},
    )
    for section, (sec_token, extra) in non_material_tokens.items():
        _assert_rebinds(
            client,
            "/api/workbench/v1/dashboard/analysis",
            sec_token,
            fresh=True,
            query={"section": section, **extra},
        )
    material_after_name = _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "material"}))
    material_token_2 = material_after_name["meta"]["snapshot_ref"]
    [name_item] = [row for row in material_after_name["data"]["pending"]["items"] if row["batch_id"] == "B_PEND"]
    [name_req] = name_item["requirements"]
    assert (name_req["label"], name_req["available_quantity"]) == ("Updated Alloy Steel", 5.0)

    _commit(case, "UPDATE BatchMaterialArrivals SET quantity=7 WHERE requirement_id=?", (req_id,))
    _assert_rebinds(
        client,
        "/api/workbench/v1/dashboard/analysis",
        material_token_2,
        fresh=False,
        query={"section": "material"},
    )
    material_reloaded = _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string={"section": "material"}))
    [arr_item] = [row for row in material_reloaded["data"]["pending"]["items"] if row["batch_id"] == "B_PEND"]
    [arr_req] = arr_item["requirements"]
    assert (arr_req["label"], arr_req["available_quantity"]) == ("Updated Alloy Steel", 10.0)
    for section, (sec_token, extra) in non_material_tokens.items():
        _assert_rebinds(
            client,
            "/api/workbench/v1/dashboard/analysis",
            sec_token,
            fresh=True,
            query={"section": section, **extra},
        )


def test_initial_outsourcing_registration_advances_dashboard_items_without_staling_preflight_trial_or_analysis(
    trial_case,
):
    """首次外协登记通过触发器写入 WorkbenchDashboardItems 并推进 outsourcing 与 dashboard_items，
    但不污染预检 36 键、试调建稿与值班台 8 个独立分析分区读票；仅值班台首屏读票返回 409 snapshot_stale。"""
    case = trial_case
    plan_ref = trial_support.official(case)["base"]["plan_ref"]
    low, high = datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 10))
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,status) "
        "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 10:00:00',?,?,'maintenance','active')",
        (low, high),
    )
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_EXT','Alloy','kg')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date) VALUES ('B_PEND_EXT','P1',4,'2026-09-12')")
    case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status,"
        "reviewed_batch_quantity,quantity_review_required) "
        "VALUES ('B_PEND_EXT','MAT_EXT',8,2,'partial',4,0)"
    )
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('XT1','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('XS1','Supplier',172800000000)")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('XS1','XT1')")
    case.batch("XB1")
    case.operation(
        batch="XB1",
        seq=1,
        op_type_id="XT1",
        op_type_name="Heat treatment",
        source="external",
        machine_id=None,
        operator_id=None,
        supplier_id="XS1",
        setup_us=0,
        unit_us=0,
        ext_us=172800000000,
    )
    case.batch("B_SELF")
    case.operation(batch="B_SELF", seq=1, setup_us=0, unit_us=3600000000)
    case.conn.commit()

    install_wall_clock(case.app, lambda: NOW)
    case.app.config.update(TESTING=True, WORKBENCH_RUN_JOBS_ENABLED=True)
    case.app.extensions["workbench_run_dispatcher"] = SimpleNamespace(wake=lambda: None)
    case.app.extensions["aps.ensure_request_db"] = lambda: g.db
    bp = Blueprint("outsourcing_revision_isolation", __name__)
    register_preflight_routes(bp)
    register_scheduling_job_routes(bp)
    register_trial_routes(bp)
    register_dashboard_routes(bp)
    register_outsourcing_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = case.conn

    client = case.app.test_client()

    # 1) 先在同一应用实例取齐另一自制批次排产检查票、试调建稿预检票、8 个值班台独立分析分区读票与值班台首屏读票。
    pf_data = _ok(client.post("/api/workbench/v1/scheduling/preflight", json=case.settings("B_SELF")))["data"]
    assert pf_data["blockers"] == []
    input_ref = pf_data["input_ref"]
    pre_run_preview = _ok(client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": input_ref}))["data"]
    assert pre_run_preview["write_context"]["capabilities"]["scheduling.run"] is True

    trial_intent = {"base": {"plan_ref": plan_ref}}
    trial_token = _ok(client.post("/api/workbench/v1/trial/drafts/preview", json=trial_intent))["data"]["write_context"][
        "write_token"
    ]

    machine_ref = case.ref("machine", "M1")
    analysis_queries = (
        {"section": "overview"},
        {"section": "delivery"},
        {"section": "timeline"},
        {"section": "material"},
        {"section": "actual"},
        {"section": "downtime"},
        {"section": "pressure"},
        {"section": "resource_days", "resource_ref": machine_ref},
    )
    analysis_tokens = [
        (
            query,
            _ok(client.get("/api/workbench/v1/dashboard/analysis", query_string=query))["meta"]["snapshot_ref"],
        )
        for query in analysis_queries
    ]
    assert len(analysis_tokens) == 8
    dashboard_token = _ok(client.get("/api/workbench/v1/dashboard"))["meta"]["snapshot_ref"]

    # 2) 调用真实首次外协登记预览与提交命令。
    tracked_keys = PREFLIGHT_SOURCE_KEYS + ("outsourcing", "dashboard_items")
    before_revs = read_source_revisions(case.conn, tracked_keys)
    ext_op_ref = case.conn.execute(
        "SELECT r.ref FROM WorkbenchPlanSourceRefs r JOIN BatchOperations o ON r.source_key=CAST(o.id AS TEXT) "
        "WHERE r.active=1 AND o.op_code='XB1-1'"
    ).fetchone()[0]
    outsourcing_payload = {
        "target": {
            "kind": "single",
            "batch_ref": case.ref("batch", "XB1"),
            "supplier_ref": case.ref("supplier", "XS1"),
            "operation_refs": [ext_op_ref],
        },
        "sent": "2026-09-07T09:00:00",
        "planned": "2026-09-09T12:00:00",
        "confirmedState": "in_transit",
        "declared_operator": "Shipping clerk",
        "reason": "Checked dispatch sheet 01",
    }
    out_preview = _ok(client.post("/api/workbench/v1/outsourcing/receipts/preview", json={"input": outsourcing_payload}))[
        "data"
    ]
    out_confirm = client.post(
        "/api/workbench/v1/outsourcing/receipts",
        json={
            "request_key": "outsourcing-first-reg-0001",
            "write_token": out_preview["write_context"]["write_token"],
            "input": outsourcing_payload,
        },
    )
    assert out_confirm.status_code == 200 and out_confirm.get_json()["result"] == "committed", out_confirm.get_json()

    after_revs = read_source_revisions(case.conn, tracked_keys)
    assert after_revs["outsourcing"] > before_revs["outsourcing"]
    assert after_revs["dashboard_items"] > before_revs["dashboard_items"]
    assert len(PREFLIGHT_SOURCE_KEYS) == 36
    assert {k: after_revs[k] for k in PREFLIGHT_SOURCE_KEYS} == {k: before_revs[k] for k in PREFLIGHT_SOURCE_KEYS}

    # 3) 另一批次原排产预览票仍 200 且可排产，8 个独立分析分区续读 200，值班台首屏续读 409 snapshot_stale，原试调票建稿成功。
    post_run_preview = _ok(client.post("/api/workbench/v1/scheduling/runs/preview", json={"input_ref": input_ref}))["data"]
    assert post_run_preview["write_context"]["capabilities"]["scheduling.run"] is True

    for query, snap_token in analysis_tokens:
        _assert_rebinds(client, "/api/workbench/v1/dashboard/analysis", snap_token, fresh=True, query=query)

    _assert_rebinds(client, "/api/workbench/v1/dashboard", dashboard_token, fresh=False)

    created_trial = client.post(
        "/api/workbench/v1/trial/drafts",
        json={
            "request_key": "trial-create-after-outsourcing-0001",
            "write_token": trial_token,
            "input": trial_intent,
        },
    )
    assert created_trial.status_code == 200 and created_trial.get_json()["result"] == "committed", created_trial.get_json()


# ---- 计划明细全接口 ----

_PLAN_COVERED = {"WorkbenchEntityRefs": ("machines", "operators", "op_types")}


def test_plan_endpoints_bind_exactly_the_tables_they_read_and_ignore_unrelated_materials(ledger_case):
    case, _ = _report_case(ledger_case)
    conn = case.conn
    conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T1')")
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)", (_PERIODS,))
    conn.commit()
    publish_official_plan(
        conn,
        2,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END,
          "basis_kind": "execution_seed"}],
    )
    conn.commit()
    plan_ref = case.plan_ref(2)
    client = _client(case, register_plan_read_routes)

    assert PLAN_CATALOG_SOURCE_KEYS == ("schedule_history",)
    with _columns_read(conn) as catalog_reads:
        catalog_p1 = _ok(client.get("/api/workbench/v1/plans", query_string={"collection": "history", "size": 1}))
        catalog_token = catalog_p1["meta"]["snapshot_ref"]
        _ok(
            client.get(
                "/api/workbench/v1/plans",
                query_string={
                    "collection": "history",
                    "size": 1,
                    "cursor": catalog_p1["data"]["page"]["next_cursor"],
                    "snapshot_ref": catalog_token,
                },
            )
        )
    _assert_binds_exactly(conn, catalog_reads, PLAN_CATALOG_SOURCE_KEYS, {})

    with _columns_read(conn) as reads:
        workspace = _ok(client.get(f"/api/workbench/v1/plans/{plan_ref}/workspace"))
        token = workspace["meta"]["snapshot_ref"]
        _ok(client.get(f"/api/workbench/v1/plans/{plan_ref}/tasks", query_string={"snapshot_ref": token}))
        _ok(client.get(f"/api/workbench/v1/plans/{plan_ref}/gantt-graph", query_string={"snapshot_ref": token}))
        _ok(client.get(f"/api/workbench/v1/plans/{plan_ref}/capacity", query_string={"snapshot_ref": token}))
        _ok(client.get(f"/api/workbench/v1/plans/{plan_ref}/baseline", query_string={"snapshot_ref": token}))
        exported = client.get(
            f"/api/workbench/v1/plans/{plan_ref}/export",
            query_string={"snapshot_ref": token, "format": "csv"},
        )
        assert exported.status_code == 200
    _assert_binds_exactly(conn, reads, PLAN_SOURCE_KEYS, _PLAN_COVERED)

    # 新建无关 Materials 不让计划旧票过期（续读 200）；修改计划内 Machines 名称则明细票 409 snapshot_stale、目录票保持有效。
    _commit(case, "INSERT INTO Materials(material_id,name) VALUES ('MAT_PLAN_UNRELATED','Unrelated Steel')")
    _assert_rebinds(client, f"/api/workbench/v1/plans/{plan_ref}/workspace", token, fresh=True)
    _commit(case, "UPDATE Machines SET name='Lathe renamed for plan' WHERE machine_id='M1'")
    _assert_rebinds(client, f"/api/workbench/v1/plans/{plan_ref}/workspace", token, fresh=False)
    _assert_rebinds(client, "/api/workbench/v1/plans", catalog_token, fresh=True, query={"collection": "history", "size": 1})

    # 新发布正式计划（推进 schedule_history）则计划目录旧票过期。
    publish_official_plan(
        conn,
        3,
        [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END,
          "basis_kind": "execution_seed"}],
    )
    conn.commit()
    _assert_rebinds(client, "/api/workbench/v1/plans", catalog_token, fresh=False, query={"collection": "history", "size": 1})


# ---- 批次领域 ----

_BATCH_COVERED = {
    "WorkbenchEntityRefs": (
        "batches",
        "parts",
        "part_operations",
        "external_groups",
        "machines",
        "operators",
        "suppliers",
        "op_types",
        "materials",
    ),
    "WorkbenchCommandReceipts": ("execution_ledger",),
}


def test_batch_reads_covered_by_narrowed_keys_and_shift_profile_create_keeps_detail_token_valid(ledger_case):
    from core.infrastructure.transaction import TransactionManager
    from core.services.process.workflow_settlement import settle_part_workflows
    from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

    case, conn = ledger_case, ledger_case.conn
    conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_FREE','Steel','kg')")
    conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no='P1'")
    conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',1,'T1','Turning','internal',0,3600000000)"
    )
    conn.commit()
    with TransactionManager(conn).transaction(begin_immediate=True):
        settle_part_workflows(conn, ["P1"], now=datetime(2026, 9, 9))
    part_name = conn.execute("SELECT part_name FROM Parts WHERE part_no='P1'").fetchone()[0]
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,remark) VALUES ('B_FREE','P1',?,5,'initial-remark')",
        (part_name,),
    )
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('B_FREE_01','B_FREE',1,'T1','Turning','internal',0,3600000000)"
    )
    trial_support.record_template_births(conn, "B_FREE")
    conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES ('B_FREE','MAT_FREE',10,4,'partial')"
    )
    req_id = conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='B_FREE'").fetchone()[0]
    conn.execute("UPDATE BatchMaterials SET reviewed_batch_quantity=5, quantity_review_required=0 WHERE id=?", (req_id,))
    # B_FREE 拆出过的卡：卡的详情另读父批过结构门的事实，这些读取也要被批次来源修订盖住。
    conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity) VALUES ('B_FREE-1','P1',?,1)", (part_name,))
    conn.commit()
    with TransactionManager(conn).transaction():
        BatchMaterialStageRepository(conn).record_split("B_FREE", "B_FREE-1", 6, 1, "2026-09-09")

    def register_all(bp):
        register_batch_routes(bp)
        register_resource_routes(bp)

    client = _client(case, register_all)
    free_ref = case.ref("batch", "B_FREE")

    with _columns_read(conn) as reads:
        listing = _ok(client.get("/api/workbench/v1/entities/batch"))
        list_token = listing["meta"]["snapshot_ref"]
        detail_read = _ok(client.get(f"/api/workbench/v1/entities/batch/{free_ref}"))
        detail_snap = detail_read["meta"]["snapshot_ref"]
        _ok(
            client.get(
                f"/api/workbench/v1/entities/batch/{free_ref}",
                query_string={"snapshot_ref": detail_snap},
            )
        )
        card = _ok(client.get(f"/api/workbench/v1/entities/batch/{case.ref('batch', 'B_FREE-1')}"))
        assert card["data"]["split_lineage"]["parent"]["business_code"] == "B_FREE"
        _ok(
            client.post(
                f"/api/workbench/v1/entities/batch/{free_ref}/sync-preview",
                json={"input": {}, "snapshot_ref": detail_snap},
            )
        )
        split_preview = _ok(
            client.post(
                f"/api/workbench/v1/entities/batch/{free_ref}/split-preview",
                json={"input": {"as_of_date": "2026-09-09"}, "snapshot_ref": detail_snap},
            )
        )
        assert split_preview["data"]["quantity"] == 2
        export_preview = _ok(
            client.post(
                "/api/workbench/v1/entities/batch/export-preview",
                json={"selection": "selected", "scope": {"snapshot_ref": list_token}, "refs": [free_ref]},
            )
        )
        exported = client.get(
            "/api/workbench/v1/entities/batch/export",
            query_string={"export_ref": export_preview["data"]["export_ref"]},
        )
        assert exported.status_code == 200
    keys, bound = _keys_by_table(conn), set(BATCH_SOURCE_KEYS)
    read_tables = {table for table, _column in reads} - _NOT_SOURCES
    unbound = sorted(
        table
        for table in read_tables
        if not (keys.get(table, set()) & bound)
        and not (table in _BATCH_COVERED and set(_BATCH_COVERED[table]) <= bound)
    )
    assert unbound == []

    # 经真实 HTTP 入口新增无人使用的 shift_profile 后，原单批详情读票续读 200，持原详情写令牌改备注 200 committed。
    detail = _ok(client.get(f"/api/workbench/v1/entities/batch/{free_ref}"))
    detail_token = detail["meta"]["snapshot_ref"]
    write_token = detail["data"]["write_context"]["write_token"]

    shift_list = _ok(client.get("/api/workbench/v1/entities/shift_profile"))
    shift_created = client.post(
        "/api/workbench/v1/entities/shift_profile/create",
        json={
            "request_key": "shift-create-unrelated-001",
            "write_token": shift_list["data"]["create_context"]["write_token"],
            "input": {
                "business_code": "SP_UNUSED",
                "label": "Unused Shift",
                "fields": {
                    "anchor_date": "2026-09-09",
                    "cycle_days": 1,
                    "pattern": [
                        {
                            "day_offset": 0,
                            "is_rest": False,
                            "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
                        }
                    ],
                },
            },
        },
    )
    assert shift_created.status_code == 200, shift_created.get_json()
    assert shift_created.get_json()["result"] == "committed"

    _assert_rebinds(client, f"/api/workbench/v1/entities/batch/{free_ref}", detail_token, fresh=True)
    updated = client.post(
        f"/api/workbench/v1/entities/batch/{free_ref}/update",
        json={
            "request_key": "batch-remark-after-shift-01",
            "write_token": write_token,
            "input": {"fields": {"remark": "remark-after-unrelated-shift"}},
        },
    )
    assert updated.status_code == 200, updated.get_json()
    assert updated.get_json()["result"] == "committed"
    assert (
        conn.execute("SELECT remark FROM Batches WHERE batch_id='B_FREE'").fetchone()[0]
        == "remark-after-unrelated-shift"
    )


def test_same_value_calibration_adoption_does_not_stale_preflight_while_value_change_does(ledger_case):
    """MIN11：PREFLIGHT_SOURCE_KEYS 不再绑定审计表 calibration_adoptions——同值定额采用只写审计表不使排产检查过期，
    异值定额采用更新 PartOperations 正常使旧检查过期。"""
    from core.models.workbench_command import WorkbenchCommandOutcome
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from data.repositories.workbench_command_repo import WorkbenchCommandRepository

    assert "calibration_adoptions" not in PREFLIGHT_SOURCE_KEYS
    conn = ledger_case.conn
    # R5-OD32：WorkbenchCalibrationAdoptions 不再维护无读者的源修订种子与触发器。
    assert conn.execute(
        "SELECT 1 FROM WorkbenchSourceRevisions WHERE source_key='calibration_adoptions'"
    ).fetchone() is None
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='WorkbenchCalibrationAdoptions' "
        "AND name LIKE 'wb_src_rev_%'"
    ).fetchall() == []
    conn.execute(
        "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, setup_us, unit_us, status) "
        "VALUES ('P1', 1, 'T1', 'Turning', 'internal', 0, 3600000000, 'active')"
    )
    conn.commit()
    tpl_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND active=1 LIMIT 1"
    ).fetchone()[0]

    recorded = ProductionFactsCapture(conn).revisions_record()
    # 同值定额采用只写审计表 WorkbenchCalibrationAdoptions（不动 PartOperations）：预检修订不变。
    req_key = "calibration-same-value-req-0001"
    WorkbenchCommandRepository(conn).insert(
        request_key=req_key,
        receipt_ref="2" * 32,
        action="calibration.adopt",
        context_ref=tpl_ref,
        input_json="{}",
        outcome=WorkbenchCommandOutcome("committed", {"adoption_ref": "1" * 48}),
    )
    conn.execute(
        "INSERT INTO WorkbenchCalibrationAdoptions("
        "adoption_ref, template_operation_ref, request_key, template_revision_before, template_revision_after, "
        "old_unit_us, new_unit_us, reason, declared_operator, application_operator, "
        "adopted_at, generated_at, method_version, sample_count, evidence_json, template_before, template_after"
        ") VALUES (?, ?, ?, 1, 1, 3600000000, 3600000000, 'same', 'op', 'app', "
        "'2026-09-09T08:00:00', '2026-09-09T08:00:00', 'v1', 5, '[]', '{}', '{}')",
        ("1" * 48, tpl_ref, req_key),
    )
    conn.commit()
    assert ProductionFactsCapture(conn).matches_recorded(recorded) is True

    # 异值定额采用更新 PartOperations.unit_us：因 part_operations 修订号递增，旧预检正常过期。
    conn.execute("UPDATE PartOperations SET unit_us = 5400000000 WHERE part_no = 'P1' AND seq = 1")
    conn.commit()
    assert ProductionFactsCapture(conn).matches_recorded(recorded) is False


def test_resource_kind_revisions_count_downtimes_and_calendars_and_strip_related_revisions(ledger_case):
    from io import BytesIO

    from tests.workbench.resource_file_support import file_bytes
    from web.routes.workbench.materials import register_material_routes
    from web.routes.workbench.relation_files import register_relation_file_routes
    from web.routes.workbench.resource_actions import register_resource_action_routes
    from web.routes.workbench.resource_table_queries import register_resource_table_routes

    assert MATERIAL_SOURCE_KEYS == ("materials", "batch_materials")
    assert OUTSOURCING_SOURCE_KEYS == ("outsourcing", "batches", "batch_operations", "parts", "suppliers")
    assert {kind: len(keys) for kind, keys in RESOURCE_SOURCE_KEYS_BY_KIND.items()} == {
        "machine": 9,
        "operator": 11,
        "supplier": 7,
        "op_type": 13,
        "machine_group": 2,
        "shift_profile": 3,
    }

    case, conn = ledger_case, ledger_case.conn
    low, high = datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 10))
    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='T1'")
    conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O_SKILL','Skill Operator','active')")
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O_SKILL',0)")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('S1','Sup1',259200000000,'active')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T1')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('S2','Sup2',259200000000,'active')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S2','T1')")
    conn.execute("INSERT INTO WorkbenchMachineGroups(group_id,name) VALUES ('MG1','Group 1')")
    conn.execute(
        "INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('SP1','Day','2026-09-01',1)"
    )
    conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) VALUES ('SP1',0,0,?)",
        (_PERIODS,),
    )
    conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail,status) "
        "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 10:00:00',?,?,'maintenance','initial note','active')",
        (low, high),
    )
    conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,remark,periods_json) "
        "VALUES ('O1','2026-09-09','workday',10000,'yes','yes','initial remark',?)",
        (_PERIODS,),
    )
    conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT1','Steel','kg')")
    conn.commit()

    assert read_resource_source_revisions(conn, "machine")["downtime:M1"] == 1
    assert read_resource_source_revisions(conn, "operator")["calendar:O1"] == 1

    def register_all(bp):
        register_resource_routes(bp)
        register_resource_table_routes(bp)
        register_resource_action_routes(bp)
        register_relation_file_routes(bp)
        register_material_routes(bp)

    client = _client(case, register_all)
    client.application.config["EXCEL_MAX_UPLOAD_BYTES"] = 4 * 1024 * 1024
    tokens = {
        kind: _ok(client.get(f"/api/workbench/v1/entities/{kind}"))["meta"]["snapshot_ref"]
        for kind in RESOURCE_SOURCE_KEYS_BY_KIND
    }
    mat_token = _ok(client.get("/api/workbench/v1/entities/material"))["meta"]["snapshot_ref"]

    # 1) 单改停机备注与个人日历备注/时段：列表重读内容不变，对应旧票保持 200；增删计数才使对应资源旧票 409，不误伤其余子类。
    machine_before = _ok(client.get("/api/workbench/v1/entities/machine"))["data"]["entities"]
    operator_before = _ok(client.get("/api/workbench/v1/entities/operator"))["data"]["entities"]
    _commit(case, "UPDATE MachineDowntimes SET reason_detail='edited note' WHERE machine_id='M1'")
    _commit(
        case,
        "UPDATE OperatorCalendar SET remark='edited remark', "
        "periods_json='[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]' "
        "WHERE operator_id='O1' AND date='2026-09-09'",
    )
    assert _ok(client.get("/api/workbench/v1/entities/machine"))["data"]["entities"] == machine_before
    assert _ok(client.get("/api/workbench/v1/entities/operator"))["data"]["entities"] == operator_before
    for kind, tok in tokens.items():
        _assert_rebinds(client, f"/api/workbench/v1/entities/{kind}", tok, fresh=True)

    conn.execute("DELETE FROM MachineDowntimes WHERE machine_id='M1'")
    assert "downtime:M1" not in read_resource_source_revisions(conn, "machine")
    conn.rollback()
    assert read_resource_source_revisions(conn, "machine")["downtime:M1"] == 1
    _assert_rebinds(client, "/api/workbench/v1/entities/machine", tokens["machine"], fresh=True)

    _commit(case, "DELETE FROM MachineDowntimes WHERE machine_id='M1'")
    _assert_rebinds(client, "/api/workbench/v1/entities/machine", tokens["machine"], fresh=False)
    for kind in ("operator", "supplier", "op_type", "machine_group", "shift_profile"):
        _assert_rebinds(client, f"/api/workbench/v1/entities/{kind}", tokens[kind], fresh=True)

    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='O1'")
    assert "calendar:O1" not in read_resource_source_revisions(conn, "operator")
    conn.rollback()
    assert read_resource_source_revisions(conn, "operator")["calendar:O1"] == 1
    _assert_rebinds(client, "/api/workbench/v1/entities/operator", tokens["operator"], fresh=True)

    _commit(case, "DELETE FROM OperatorCalendar WHERE operator_id='O1'")
    _assert_rebinds(client, "/api/workbench/v1/entities/operator", tokens["operator"], fresh=False)
    for kind in ("supplier", "op_type", "machine_group", "shift_profile"):
        _assert_rebinds(client, f"/api/workbench/v1/entities/{kind}", tokens[kind], fresh=True)

    # 物料 2 键：改 Batches/Parts 不使物料读票过期；事务内改 Materials 后 ROLLBACK 旧票仍 200，提交后旧票 409。
    _commit(case, "UPDATE Parts SET part_name='Part Renamed' WHERE part_no='P1'")
    _assert_rebinds(client, "/api/workbench/v1/entities/material", mat_token, fresh=True)
    before_mat_rev = read_source_revisions(conn, ("materials",))["materials"]
    conn.execute("UPDATE Materials SET remark='rolled back mat remark' WHERE material_id='MAT1'")
    assert read_source_revisions(conn, ("materials",))["materials"] > before_mat_rev
    conn.rollback()
    assert read_source_revisions(conn, ("materials",))["materials"] == before_mat_rev
    _assert_rebinds(client, "/api/workbench/v1/entities/material", mat_token, fresh=True)
    _commit(case, "UPDATE Materials SET remark='mat remark' WHERE material_id='MAT1'")
    _assert_rebinds(client, "/api/workbench/v1/entities/material", mat_token, fresh=False)

    # 2) 关联项去 revision：供应商新建/编辑/CSV 导入预检及设备授权关系 CSV 预检后，
    # 给无关操作工 O_SKILL 增加 T1 技能与 M1 设备授权（推进 T1、M1、O_SKILL 的 WorkbenchEntityRefs.revision），全部确认保持 200 committed。
    sup_list = _ok(client.get("/api/workbench/v1/entities/supplier"))["data"]
    sup_create_token = sup_list["create_context"]["write_token"]
    s1_ref = case.ref("supplier", "S1")
    s1_write_token = _ok(client.get(f"/api/workbench/v1/entities/supplier/{s1_ref}"))["data"]["write_context"]["write_token"]
    op_type_ref = case.ref("op_type", "T1")
    m1_ref = case.ref("machine", "M1")
    before_op_type_rev = _op_type_ref_revision(case)
    before_m1_rev = conn.execute("SELECT revision FROM WorkbenchEntityRefs WHERE ref = ?", (m1_ref,)).fetchone()[0]

    csv_bytes = file_bytes(
        [("S_CSV", "CSV Supplier", "可用", 4.0, "T1"), ("S2", "Sup2", "可用", 3.5, "T1")],
        "csv",
        ("编号", "名称", "状态", "默认周期", "外协工种编号"),
    )
    sup_csv_preview = _ok(
        client.post(
            "/api/workbench/v1/imports/supplier/preview",
            data={"file": (BytesIO(csv_bytes), "suppliers.csv"), "format": "csv", "mode": "upsert"},
            content_type="multipart/form-data",
        )
    )["data"]
    assert sup_csv_preview["can_confirm"] is True

    rel_bytes = file_bytes(
        [("O1", "M1", "普通", "是")],
        "csv",
        ("工号", "设备编号", "技能等级", "主操设备"),
    )
    rel_csv_preview = _ok(
        client.post(
            "/api/workbench/v1/relation-files/operator_machine/preview",
            data={"file": (BytesIO(rel_bytes), "relations.csv"), "format": "csv", "mode": "upsert"},
            content_type="multipart/form-data",
        )
    )["data"]
    assert rel_csv_preview["can_confirm"] is True

    # 通过公开人员编辑与设备授权入口给无关人员 O_SKILL 增加 T1 技能和 M1 授权，真实推进 T1 与 M1 的 WorkbenchEntityRefs.revision。
    op_ref = case.ref("operator", "O_SKILL")
    op_detail = _ok(client.get(f"/api/workbench/v1/entities/operator/{op_ref}"))["data"]
    op_updated = client.post(
        f"/api/workbench/v1/entities/operator/{op_ref}/update",
        json={
            "request_key": "op-add-both-skill-001",
            "write_token": op_detail["write_context"]["write_token"],
            "input": {"relationships": {"skill_refs": [op_type_ref]}},
        },
    )
    assert op_updated.status_code == 200 and op_updated.get_json()["result"] == "committed"
    _commit(case, "INSERT INTO OperatorMachine(operator_id,machine_id,skill_level,is_primary) VALUES ('O_SKILL','M1','normal','no')")
    assert _op_type_ref_revision(case) > before_op_type_rev
    assert conn.execute("SELECT revision FROM WorkbenchEntityRefs WHERE ref = ?", (m1_ref,)).fetchone()[0] > before_m1_rev

    sup_created = client.post(
        "/api/workbench/v1/entities/supplier/create",
        json={
            "request_key": "sup-create-after-op-skill-001",
            "write_token": sup_create_token,
            "input": {
                "business_code": "S_NEW",
                "label": "New Supplier",
                "fields": {"status": "active", "default_days": 2.0},
                "relationships": {"op_type_refs": [op_type_ref]},
            },
        },
    )
    assert sup_created.status_code == 200 and sup_created.get_json()["result"] == "committed", sup_created.get_json()

    sup_updated = client.post(
        f"/api/workbench/v1/entities/supplier/{s1_ref}/update",
        json={
            "request_key": "sup-update-after-op-skill-001",
            "write_token": s1_write_token,
            "input": {"fields": {"remark": "updated after op skill"}},
        },
    )
    assert sup_updated.status_code == 200 and sup_updated.get_json()["result"] == "committed", sup_updated.get_json()

    sup_csv_confirmed = client.post(
        "/api/workbench/v1/imports/supplier/confirm",
        json={
            "request_key": "sup-csv-confirm-after-skill-001",
            "write_token": sup_csv_preview["write_context"]["write_token"],
            "input": {"preview_ref": sup_csv_preview["preview_ref"]},
        },
    )
    assert sup_csv_confirmed.status_code == 200 and sup_csv_confirmed.get_json()["result"] == "committed", (
        sup_csv_confirmed.get_json()
    )

    rel_csv_confirmed = client.post(
        "/api/workbench/v1/relation-files/operator_machine/confirm",
        json={
            "request_key": "rel-csv-confirm-after-skill-001",
            "write_token": rel_csv_preview["write_context"]["write_token"],
            "input": {"preview_ref": rel_csv_preview["preview_ref"]},
        },
    )
    assert rel_csv_confirmed.status_code == 200 and rel_csv_confirmed.get_json()["result"] == "committed", (
        rel_csv_confirmed.get_json()
    )
