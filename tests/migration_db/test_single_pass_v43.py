"""Current startup checks structure only; restore admits the backup source before touching the database."""

import logging
from contextlib import closing
from datetime import datetime

import pytest

from core.infrastructure import database
from core.infrastructure.backup import BackupManager, admit_backup
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.single_pass_indexes_schema import ADDED
from core.infrastructure.sqlite_integrity import BackupIntegrityError, BackupVersionIncompatibleError
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository
from tests._support.sqlite_connection import ensure_schema
from tests.workbench.wb_catalog_support import ensure_history_head, insert_schedule_row, insert_schedule_rows

LOGGER = logging.getLogger(__name__)


def _plan(conn):
    conn.executescript("""INSERT INTO Parts(part_no,part_name) VALUES ('P','Part');
        INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B','P',1);
        INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_us,unit_us) VALUES (1,'B-1','B',1,'Turning',0,0);""")
    ensure_history_head(conn, 1, schedule_time="2026-10-15T08:00:00")
    insert_schedule_row(conn, 1, 1, "2026-10-15T08:00:00", "2026-10-15T09:00:00", schedule_id=1)


def test_current_startup_check_reads_structure_without_writes(tmp_path):
    path = str(tmp_path / "current.db")
    ensure_schema(path, LOGGER)
    with closing(database.get_connection(path)) as conn, conn:
        _plan(conn)
    with closing(database.get_connection(path)) as conn:
        conn.execute("PRAGMA query_only = ON")
        database.ensure_schema_on_connection(conn, LOGGER)


def test_single_pass_indexes_are_present_and_used_for_single_column_lookups(tmp_path):
    path = str(tmp_path / "current.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert set(ADDED) <= indexes
        assert "idx_batch_ops_batch_seq_unique" in indexes
        assert "idx_part_operations_part" not in indexes
        for table, column, name in (
            ("BatchMaterials", "batch_id", "idx_batch_materials_batch"),
            ("BatchOperations", "supplier_id", "idx_batch_operations_supplier"),
            ("PartOperations", "supplier_id", "idx_part_operations_supplier"),
        ):
            plan = conn.execute("EXPLAIN QUERY PLAN SELECT id FROM " + table + " WHERE " + column + "=?", ("key",))
            assert any(name in row[3] for row in plan)
        # 资源页的引用计数与校准取“该模板最近一次采用”，按仓储实际发出的语句各自命中索引，不扫整张业务表。
        statements = []
        conn.set_trace_callback(statements.append)
        counts = WorkbenchResourceTableRepository(conn)
        for kind in ("op_type", "machine", "operator"):
            counts.assigned_counts(kind, ["R1"])
        WorkbenchCalibrationAdoptionRepository(conn).latest_adoption("0" * 48)
        conn.set_trace_callback(None)
        for read, name in (
            ("FROM PartOperations WHERE op_type_id", "idx_part_operations_op_type"),
            ("FROM BatchOperations WHERE op_type_id", "idx_batch_operations_op_type"),
            ("FROM BatchOperations WHERE machine_id", "idx_batch_operations_machine"),
            ("FROM BatchOperations WHERE operator_id", "idx_batch_operations_operator"),
            ("FROM WorkbenchCalibrationAdoptions WHERE template_operation_ref", "idx_wb_calibration_adoption_template"),
        ):
            sql = next(statement for statement in statements if read in statement)
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql)
            assert any(name in row[3] for row in plan), sql


@pytest.mark.parametrize(
    ("backup_kind", "reason"),
    [("v50", "SchemaVersion=50 低于当前程序支持版本"), ("empty", "SchemaVersion=0 低于当前程序支持版本")],
)
def test_restore_admission_refuses_a_non_current_backup(tmp_path, backup_kind, reason):
    """恢复源准入与非空库启动同一套规则：旧版本库与 0 业务表空库在只读源连接上就被拒，不会被补成新库。"""
    if backup_kind == "v50":
        # 上一版程序做的备份：SchemaVersion 停在 50；版本号先于结构核对，旧版本一律拒绝。
        path = str(tmp_path / "live.db")
        ensure_schema(path, LOGGER)
        with closing(database.get_connection(path)) as conn, conn:
            _plan(conn)
        source = BackupManager(path, str(tmp_path / "backups"), logger=LOGGER).backup(suffix="external")
        with closing(database.get_connection(source)) as conn, conn:
            conn.execute("UPDATE SchemaVersion SET version = 50 WHERE id = 1")
    else:
        source = str(tmp_path / "aps_backup_empty.db")
        (tmp_path / "aps_backup_empty.db").write_bytes(b"")
    with pytest.raises(BackupIntegrityError, match=reason) as exc_info:
        admit_backup(source)
    if backup_kind == "v50":
        assert isinstance(exc_info.value, BackupVersionIncompatibleError)
        assert (exc_info.value.mismatch_kind, exc_info.value.actual_version, exc_info.value.expected_version) == (
            "older_version",
            50,
            CURRENT_SCHEMA_VERSION,
        )
    else:
        assert not isinstance(exc_info.value, BackupVersionIncompatibleError)


def test_retained_sql_readers_use_integer_endpoints_without_row_udf_parsing(tmp_path):
    from datetime import datetime

    from core.shared.local_datetime import LocalWindow, datetime_to_us
    from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository, plan_time_span
    from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

    path = str(tmp_path / "time-readers.db")
    ensure_schema(path, LOGGER)
    conn = database.get_connection(path)
    try:
        _plan(conn)
        conn.executescript("""INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe');
            INSERT INTO BatchOperations(id,op_code,batch_id,seq,op_type_name,setup_us,unit_us)
                VALUES (2,'B-2','B',2,'Turning',0,0),(3,'B-3','B',3,'Turning',0,0);
            UPDATE Batches SET due_date='2026-10-15';""")
        insert_schedule_rows(
            conn,
            1,
            [
                {
                    "id": 2,
                    "op_id": 2,
                    "machine_id": "M1",
                    "start_time": "2026-10-15T09:00:00",
                    "end_time": "2026-10-15T09:30:00",
                },
                {
                    "id": 3,
                    "op_id": 3,
                    "machine_id": "M1",
                    "start_time": "2026-10-15T08:00:00.123456",
                    "end_time": "2026-10-15T08:00:00.123456",
                },
            ],
        )
        conn.commit()
        repo = SchedulePlanQueryRepository(conn)
        basis_repo = SchedulePlannedBasisRepository(conn)
        common = {"version": 1}
        rows = repo.list_planned_machine_spans_between(
            **common, machine_ids=["M1"], start=datetime(2026, 10, 15, 8), end=datetime(2026, 10, 15, 10), limit=10
        )
        util_rows = repo.list_utilization_operation_rows(
            **common, start=datetime(2026, 10, 15, 8), end=datetime(2026, 10, 15, 10), limit=10
        )
        # 设备 M1 上只读出那段区间，按保存的整数微秒比较；亚秒点事件不占设备时长，在 SQL 里就排除。
        assert [(row["start_us"], row["end_us"]) for row in rows] == [
            (datetime_to_us(datetime(2026, 10, 15, 9)), datetime_to_us(datetime(2026, 10, 15, 9, 30)))
        ]
        # 利用率明细同样只读占资源时长的正时长本厂跨度，在 SQL 层排除亚秒点事件。
        assert [(row["start_us"], row["end_us"]) for row in util_rows] == [
            (datetime_to_us(datetime(2026, 10, 15, 8)), datetime_to_us(datetime(2026, 10, 15, 9))),
            (datetime_to_us(datetime(2026, 10, 15, 9)), datetime_to_us(datetime(2026, 10, 15, 9, 30))),
        ]
        # 完整计划基准查询照样按整数微秒读出这个亚秒点事件。
        full_basis = basis_repo.list_rows(
            1,
            window=LocalWindow(datetime(2026, 10, 15, 8), datetime(2026, 10, 15, 10), end_inclusive=False),
            finish_bounds_us=None,
            batch_ids=(),
            task_ref=None,
            in_use_only=False,
        )
        point_us = datetime_to_us(datetime(2026, 10, 15, 8, 0, 0, 123456))
        assert len(full_basis) == 3 and (point_us, point_us) in [(row["start_us"], row["end_us"]) for row in full_basis]
        history_row = repo.get_history_row(common["version"])
        assert history_row is not None
        span = plan_time_span(history_row)
        assert set(span) == {"start_time", "end_time", "end_includes_point"}
        assert datetime.fromisoformat(span["start_time"]) == datetime(2026, 10, 15, 8, 0)
        assert datetime.fromisoformat(span["end_time"]) == datetime(2026, 10, 15, 9, 30)
        overdue = repo.list_overdue_base_rows(**common)
        assert overdue[0]["finish_us"] == datetime_to_us(datetime(2026, 10, 15, 9, 30))
    finally:
        conn.close()


def test_startup_captures_journal_once_and_wsgi_only_observes_memory(db_env, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.services.workbench.facts.system_journal import SystemMaintenanceJournal
    from web.bootstrap import factory, workbench_system_restore
    from web.bootstrap.launcher_paths import current_runtime_owner
    from web.bootstrap.launcher_processes import current_process_executable
    from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
    from web.bootstrap.workbench_run_lifecycle import install_run_lifecycle
    from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime

    monkeypatch.setenv("APS_ENV", "production")
    journal_scan, scans = SystemMaintenanceJournal.scan, []

    def count_scans(journal, *args, **kwargs):
        scans.append(journal.directory)
        return journal_scan(journal, *args, **kwargs)

    monkeypatch.setattr(SystemMaintenanceJournal, "scan", count_scans)
    scope = str(tmp_path / "launcher")
    payload = acquire_runtime_lock(
        scope, owner=current_runtime_owner(), exe_path=current_process_executable(), db_path=db_env
    )
    runtime = gate = None
    try:
        app = factory.create_app_core()
        gate = app.extensions["workbench_request_lifecycle"]
        assert app.extensions["workbench_startup_maintenance_verified"] is True
        runtime = install_run_lifecycle(
            SimpleNamespace(install_run_runtime=install_workbench_run_runtime), app, {"payload": payload}
        )
        controller = app.extensions["workbench_system_restore_host"]
        assert runtime.ready and len(scans) == 1
        assert "workbench_startup_maintenance_verified" not in app.extensions
        calls = {"ownership": 0, "open_maintenance": 0, "presentation_maintenance": 0}
        verify = controller.verify
        boundary = factory.has_active_maintenance_lock
        presentation = workbench_system_restore.has_active_maintenance_lock

        def ownership():
            calls["ownership"] += 1
            return verify()

        def at_open(*args, **kwargs):
            calls["open_maintenance"] += 1
            return boundary(*args, **kwargs)

        def at_presentation(*args, **kwargs):
            calls["presentation_maintenance"] += 1
            return presentation(*args, **kwargs)

        monkeypatch.setattr(controller, "verify", ownership)
        monkeypatch.setattr(factory, "has_active_maintenance_lock", at_open)
        monkeypatch.setattr(workbench_system_restore, "has_active_maintenance_lock", at_presentation)
        client = app.test_client()
        assert client.get("/api/workbench/v1/not-found", buffered=True).status_code == 404
        assert client.get("/system/health", buffered=True).status_code == 200
        assert calls == {"ownership": 0, "open_maintenance": 1, "presentation_maintenance": 0}
        response = client.get("/api/workbench/v1/system/restore-host", buffered=True)
        assert response.status_code == 200 and response.get_json()["data"]["host"]["operations_available"]
        assert calls == {"ownership": 1, "open_maintenance": 1, "presentation_maintenance": 1}
        assert len(scans) == 1
    finally:
        if runtime is not None:
            assert runtime.shutdown(timeout=15)
        if gate is not None:
            assert gate.shutdown(timeout=15)
        release_runtime_lock(scope, expected_payload=payload)


def test_lifecycle_enters_recovery_without_recapturing_startup_journal(db_env, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.services.workbench.facts.system_journal import SystemMaintenanceJournal, system_journal_directory
    from web.bootstrap import factory
    from web.bootstrap.launcher_paths import current_runtime_owner
    from web.bootstrap.launcher_processes import current_process_executable
    from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
    from web.bootstrap.workbench_run_lifecycle import install_run_lifecycle, stop_run_runtime
    from web.bootstrap.workbench_system_restore_recovery import (
        RECOVERY,
        WorkbenchSystemRestoreRecoveryHost,
    )

    startup_journal = SystemMaintenanceJournal(system_journal_directory(db_env), db_env)
    startup_scope = startup_journal.admission()
    startup_journal.begin("create", database_scope=startup_scope, now=datetime.now())
    journal_scan, scans = SystemMaintenanceJournal.scan, []

    def count_scans(journal, *args, **kwargs):
        scans.append(journal.directory)
        return journal_scan(journal, *args, **kwargs)

    monkeypatch.setattr(SystemMaintenanceJournal, "scan", count_scans)
    scope = str(tmp_path / "recovery-launcher")
    payload = acquire_runtime_lock(
        scope, owner=current_runtime_owner(), exe_path=current_process_executable(), db_path=db_env
    )
    runtime = None
    try:
        monkeypatch.setenv("APS_ENV", "production")
        app = factory.create_app_core()
        assert app.extensions[RECOVERY]
        state = {"payload": payload}
        deps = SimpleNamespace(install_run_runtime=lambda *args, **kwargs: pytest.fail("Recovery started a worker"))
        runtime = install_run_lifecycle(deps, app, state)
        assert isinstance(runtime, WorkbenchSystemRestoreRecoveryHost)
        assert app.extensions[RECOVERY]
        assert state["runtime"] is runtime
        assert len(scans) == 1
        assert (
            app.test_client()
            .get("/api/workbench/v1/system/restore-host")
            .get_json()["data"]["host"]["restart_required"]
        )
        assert len(scans) == 1
    finally:
        if runtime is not None:
            stop_run_runtime(runtime)
        release_runtime_lock(scope, expected_payload=payload)


def test_source_revision_triggers_run_on_updates_of_machines_hours_and_downtimes(tmp_path):
    """修订号触发器按列清单比较新旧行：清单里留着已删的列，建库和 INSERT 都能过，UPDATE 才报错。"""
    from datetime import datetime

    from core.infrastructure.workbench_source_revisions_schema import select_source_revisions
    from core.shared.local_datetime import datetime_to_us

    path = str(tmp_path / "revisions.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        operation_ref, task_ref = conn.execute("SELECT operation_ref, task_ref FROM Schedule").fetchone()
        plan_ref = conn.execute("SELECT plan_ref FROM ScheduleHistory").fetchone()[0]
        start_us = datetime_to_us(datetime(2026, 10, 15, 8))
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M1', 'Lathe')")
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref, machine_id, start_time, end_time, start_us, end_us, reason_code) "
            "VALUES (?, 'M1', '2026-10-15 08:00:00', '2026-10-15 09:00:00', ?, ?, 'maintenance')",
            ("d" * 48, start_us, start_us + 3600 * 10**6),
        )
        conn.execute(
            "INSERT INTO WorkbenchProductionReports(report_ref, report_no, operation_ref, recorded_against_task_ref, "
            "recorded_against_plan_ref, source, recorded_at, effective_processing_hours) "
            "VALUES (?, 'R1', ?, ?, ?, 'manual', '2026-10-15T09:00:00', '0.1')",
            ("a" * 48, operation_ref, task_ref, plan_ref),
        )
        keys = ("machines", "machine_downtimes", "execution_ledger")
        before = select_source_revisions(conn, keys)
        conn.execute("UPDATE Machines SET name = 'Lathe 2' WHERE machine_id = 'M1'")
        conn.execute("UPDATE MachineDowntimes SET start_us = start_us + 60 * 1000000 WHERE machine_id = 'M1'")
        conn.execute("UPDATE WorkbenchProductionReports SET effective_processing_hours = '0.3' WHERE report_no = 'R1'")
        assert select_source_revisions(conn, keys) == {key: before[key] + 1 for key in keys}


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO Machines(machine_id, name, status) VALUES ('M2', 'Mill', 'Active')",
        "INSERT INTO Machines(machine_id, name) VALUES (' M2 ', 'Mill')",
        "INSERT INTO Machines(machine_id, name) VALUES ('M2' || char(12288), 'Mill')",
        "INSERT INTO Machines(machine_id, name) VALUES ('M' || char(0) || '2', 'Mill')",
        "INSERT INTO WorkbenchMachineGroups(group_id, name) VALUES (' G1', 'Group')",
        "INSERT INTO OperatorMachine(operator_id, machine_id, is_primary) VALUES ('O1', 'M1', '主操')",
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name) VALUES ('  ', 'B', 2, 'Turning')",
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name) VALUES ('B-2 ', 'B', 2, 'Turning')",
        "INSERT INTO MachineDowntimes(downtime_ref, machine_id, start_time, end_time, start_us, end_us, reason_code) "
        "VALUES ('111111111111111111111111111111111111111111111111', 'M1', '2026-10-15 08:00:00', '2026-10-15 08:00:00', 1, 1, 'maintenance')",
        "UPDATE Schedule SET is_point_event = 1",
    ],
    ids=[
        "status-alias",
        "padded-pk",
        "ideographic-space-pk",
        "nul-pk",
        "padded-group-pk",
        "primary-alias",
        "blank-op-code",
        "trailing-space-op-code",
        "empty-downtime",
        "point-event-with-duration",
    ],
)
def test_storage_rejects_non_canonical_enum_values_and_time_shapes(tmp_path, statement):
    """存储只收规范值：别名只在导入入口翻译，读侧因此不再为脏值留分支。"""
    import sqlite3

    path = str(tmp_path / "checks.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M1', 'Lathe')")
        conn.execute("INSERT INTO Operators(operator_id, name) VALUES ('O1', 'Worker')")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE Schedule SET start_us = start_us + 0.5",
        "UPDATE Schedule SET end_us = 'later'",
        "UPDATE Schedule SET end_us = 253402300800000000",
        "UPDATE MachineDowntimes SET end_us = 1.0e20",
        "UPDATE MachineDowntimes SET end_us = 'later'",
        "UPDATE ScheduleHistory SET op_count = 0.5",
        "UPDATE ScheduleHistory SET op_count = -1",
        "UPDATE ScheduleHistory SET op_count = 9007199254740992",
    ],
    ids=[
        "fractional-us",
        "text-us",
        "beyond-datetime-max",
        "beyond-int64",
        "downtime-text-us",
        "fractional-count",
        "negative-count",
        "count-beyond-2^53",
    ],
)
def test_storage_types_microsecond_and_count_columns_as_exact_integers(tmp_path, statement):
    """INTEGER 亲和存得下小数、非数字文本和超出 int64 的数，先后 CHECK 也拦不住（整数 < 文本）；列上的类型约束拦住，
    读侧因此直接用库里的值。"""
    import sqlite3
    from datetime import datetime

    from core.shared.local_datetime import datetime_to_us

    path = str(tmp_path / "integers.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute("INSERT INTO Machines(machine_id, name) VALUES ('M1', 'Lathe')")
        start_us = datetime_to_us(datetime(2026, 10, 15, 8))
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref, machine_id, start_time, end_time, start_us, end_us, reason_code) "
            "VALUES (?, 'M1', '2026-10-15 08:00:00', '2026-10-15 09:00:00', ?, ?, 'maintenance')",
            ("d" * 48, start_us, start_us + 3600 * 10**6),
        )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute(statement)


#: 外协周期上限 36500 天（100 年）、自制单字段工时上限 250000 小时与效率上限 200% 的存储整数。
_CYCLE_US_MAX = 3_153_600_000_000_000
_DEMAND_US_MAX = 900_000_000_000_000
_EFFICIENCY_BP_MAX = 20_000
_TWO_DAYS_US = 2 * 86_400_000_000


def _cycles(conn):
    """One row in each table that stores an external cycle in microseconds."""
    conn.executescript(f"""INSERT INTO Suppliers(supplier_id, name, default_ext_us) VALUES ('S', 'Supplier', {_TWO_DAYS_US});
        INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id)
            VALUES ('G', 'P', 1, 1, 'merged', {_TWO_DAYS_US}, 'S');
        INSERT INTO PartOperations(part_no, seq, op_type_name, source, supplier_id, ext_us, ext_group_id)
            VALUES ('P', 1, 'Heat', 'external', 'S', {_TWO_DAYS_US}, 'G');""")


def _assert_stored_integer(conn, table, column, value):
    rows = conn.execute("SELECT typeof(" + column + "), " + column + " FROM " + table).fetchall()
    assert [tuple(row) for row in rows] == [("integer", value)]


_CYCLE_COLUMNS = [
    ("Suppliers", "default_ext_us"),
    ("PartOperations", "ext_us"),
    ("ExternalGroups", "total_us"),
    ("BatchOperations", "ext_us"),
]


@pytest.mark.parametrize(
    "value",
    [0, -1, _CYCLE_US_MAX + 1, 1.5, "'later'"],
    ids=["zero", "negative", "beyond-100-years", "fraction", "text"],
)
@pytest.mark.parametrize(("table", "column"), _CYCLE_COLUMNS)
def test_storage_types_external_cycle_columns_as_microseconds_in_one_century(tmp_path, table, column, value):
    """INTEGER 亲和存得下小数和文本；列上的 CHECK 按写入的同一值域 1 微秒..36500 天拦住，读侧直接用库里的值。"""
    import sqlite3

    path = str(tmp_path / "cycles.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _cycles(conn)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute("UPDATE " + table + " SET " + column + " = " + str(value))


def test_storage_keeps_in_range_cycles_and_bumps_their_source_revisions(tmp_path):
    """1 微秒与 100 年本身照收、读回同一整数；还没设周期（NULL）只有供应商默认周期不收；改周期照常推进修订号。"""
    import sqlite3

    from core.infrastructure.workbench_source_revisions_schema import select_source_revisions

    path = str(tmp_path / "cycles.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _cycles(conn)
        keys = ("suppliers", "part_operations", "external_groups", "batch_operations")
        for value in (1, _CYCLE_US_MAX):
            before = select_source_revisions(conn, keys)
            for table, column in _CYCLE_COLUMNS:
                conn.execute("UPDATE " + table + " SET " + column + " = ?", (value,))
                _assert_stored_integer(conn, table, column, value)
            after = select_source_revisions(conn, keys)
            assert all(after[key] > before[key] for key in keys)
        for table, column in (("PartOperations", "ext_us"), ("BatchOperations", "ext_us")):
            conn.execute("UPDATE " + table + " SET " + column + " = NULL")
        with pytest.raises(sqlite3.IntegrityError, match="constraint failed"):
            conn.execute("UPDATE ExternalGroups SET total_us = NULL")
        conn.execute("UPDATE ExternalGroups SET merge_mode = 'separate', total_us = NULL")
        with pytest.raises(sqlite3.IntegrityError, match="constraint failed"):
            conn.execute("UPDATE Suppliers SET default_ext_us = NULL")


_DEMAND_COLUMNS = [
    ("PartOperations", "setup_us"),
    ("PartOperations", "unit_us"),
    ("BatchOperations", "setup_us"),
    ("BatchOperations", "unit_us"),
    ("Schedule", "setup_us"),
    ("Schedule", "unit_us"),
]


@pytest.mark.parametrize(
    "value", [-1, _DEMAND_US_MAX + 1, 1.5, "'later'"], ids=["negative", "beyond-250000h", "fraction", "text"]
)
@pytest.mark.parametrize(("table", "column"), _DEMAND_COLUMNS)
def test_storage_types_work_duration_columns_as_microseconds_up_to_250000_hours(tmp_path, table, column, value):
    """准备与单件工时存整数微秒 0..250000 小时：INTEGER 亲和存得下负数、小数和文本，列上的 CHECK 拦住。"""
    import sqlite3

    path = str(tmp_path / "durations.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_name, source) VALUES ('P', 1, 'Turning', 'internal')"
        )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute("UPDATE " + table + " SET " + column + " = " + str(value))


def test_storage_keeps_zero_and_maximum_work_durations_and_bumps_their_source_revisions(tmp_path):
    """250000 小时上限与 0（零工时）照收、读回同一整数；自制工序改工时推进修订号，正式发布推进历史+引用、撤批仅推进历史。"""
    from core.infrastructure.workbench_source_revisions_schema import select_source_revisions
    from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

    path = str(tmp_path / "durations.db")
    ensure_schema(path, LOGGER)
    keys = {"PartOperations": "part_operations", "BatchOperations": "batch_operations"}
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute(
            "INSERT INTO PartOperations(part_no, seq, op_type_name, source) VALUES ('P', 1, 'Turning', 'internal')"
        )
        for value in (_DEMAND_US_MAX, 0):
            for table, column in _DEMAND_COLUMNS:
                key = keys.get(table)
                before = select_source_revisions(conn, (key,))[key] if key is not None else None
                conn.execute("UPDATE " + table + " SET " + column + " = ?", (value,))
                _assert_stored_integer(conn, table, column, value)
                if key is not None:
                    assert select_source_revisions(conn, (key,))[key] > before, table + "." + column

        before_pub = select_source_revisions(conn, ("schedule_history", "schedule_references"))
        ensure_history_head(conn, 2, schedule_time="2026-10-15T10:00:00")
        after_pub = select_source_revisions(conn, ("schedule_history", "schedule_references"))
        assert after_pub == {
            "schedule_history": before_pub["schedule_history"] + 1,
            "schedule_references": before_pub["schedule_references"] + 1,
        }

        batch_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='B' AND active=1"
        ).fetchone()[0]
        ScheduleVersionArchiveRepository(conn).record_withdrawal(
            version=1,
            batch_ref=batch_ref,
            batch_id="B",
            withdrawn_at="2026-10-15T11:00:00",
            local_operator="local",
            declared_operator="planner",
            reason="改期",
            request_key="single-pass-withdraw-01",
        )
        after_wd = select_source_revisions(conn, ("schedule_history", "schedule_references"))
        assert after_wd == {
            "schedule_history": after_pub["schedule_history"] + 1,
            "schedule_references": after_pub["schedule_references"],
        }


def _calendar_days(conn):
    conn.executescript("""INSERT INTO Operators(operator_id, name) VALUES ('O1', 'Worker');
        INSERT INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json)
            VALUES ('2026-10-15', 'workday', 10000, 'yes', 'yes', '[]');
        INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json)
            VALUES ('O1', '2026-10-15', 'workday', 10000, 'yes', 'yes', '[]');""")


@pytest.mark.parametrize(
    "value",
    [0, -1, _EFFICIENCY_BP_MAX + 1, 0.8, 1.5, "''", "'  '", "'later'", "NULL"],
    ids=["zero", "negative", "beyond-200-percent", "ratio", "fraction", "empty", "spaces", "text", "null"],
)
@pytest.mark.parametrize("table", ["WorkCalendar", "OperatorCalendar"])
def test_storage_types_calendar_efficiency_as_basis_points(tmp_path, table, value):
    """日历效率存万分比整数 1..20000（10000 即 100%）：零、负数、超过 200%、旧比值小数、文本与空值都由列约束拦住。"""
    import sqlite3

    path = str(tmp_path / "efficiency.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _calendar_days(conn)
        with pytest.raises(sqlite3.IntegrityError, match="(CHECK|NOT NULL) constraint failed"):
            conn.execute("UPDATE " + table + " SET efficiency_bp = " + str(value))


def test_storage_keeps_extreme_calendar_efficiencies_and_bumps_their_source_revisions(tmp_path):
    """0.01%（1）、75%（7500）与 200%（20000）照收、读回同一整数；改效率照常推进两本日历的修订号。"""
    from core.infrastructure.workbench_source_revisions_schema import select_source_revisions

    path = str(tmp_path / "efficiency.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _calendar_days(conn)
        keys = ("work_calendar", "operator_calendar")
        for value in (1, 7500, _EFFICIENCY_BP_MAX):
            before = select_source_revisions(conn, keys)
            for table in ("WorkCalendar", "OperatorCalendar"):
                conn.execute("UPDATE " + table + " SET efficiency_bp = ?", (value,))
                _assert_stored_integer(conn, table, "efficiency_bp", value)
            after = select_source_revisions(conn, keys)
            assert all(after[key] > before[key] for key in keys)


def test_storage_types_plan_impact_spans_as_signed_microseconds(tmp_path):
    """影响账单的完工偏移与余量是两个时刻的整数微秒差：提前与超期都是负数照收，空值照收，小数与文本拒收。"""
    import sqlite3

    path = str(tmp_path / "impacts.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        batch_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key='B' AND active=1"
        ).fetchone()[0]
        insert = (
            "INSERT INTO WorkbenchPlanImpacts(target_kind, target_ref, reference_kind, reference_ref, batch_ref, "
            "batch_id, part_no, is_pinned, color_tier, shift_us, slack_us, details_json) "
            "VALUES ('run_candidate', ?, 'none', '', ?, 'B', 'P', 0, 'neutral', ?, ?, '{}')"
        )
        for target, shift, slack in (
            ("earlier", -3_600_000_000, -1),
            ("later", 1, 86_400_000_000),
            ("unknown", None, None),
        ):
            conn.execute(insert, (target, batch_ref, shift, slack))
        assert [
            tuple(row)
            for row in conn.execute(
                "SELECT target_ref, typeof(shift_us), shift_us, slack_us FROM WorkbenchPlanImpacts ORDER BY target_ref"
            )
        ] == [
            ("earlier", "integer", -3_600_000_000, -1),
            ("later", "integer", 1, 86_400_000_000),
            ("unknown", "null", None, None),
        ]
        for index, (shift, slack) in enumerate(((-0.5, 0), (0, 1.5), ("later", 0), (0, "later"))):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                conn.execute(insert, ("bad-" + str(index), batch_ref, shift, slack))


def test_storage_requires_the_adopted_unit_duration_of_a_calibration(tmp_path):
    """工时校准采用必须记下采用后的单件工时（整数微秒，可为 0）；原单件工时没填时可空；小数与负数拒收。"""
    import sqlite3

    path = str(tmp_path / "calibration.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _cycles(conn)
        template_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND active=1"
        ).fetchone()[0]
        insert = (
            "INSERT INTO WorkbenchCalibrationAdoptions(adoption_ref, template_operation_ref, request_key, "
            "template_revision_before, template_revision_after, old_unit_us, new_unit_us, reason, declared_operator, "
            "application_operator, adopted_at, generated_at, method_version, sample_count, evidence_json, "
            "template_before, template_after) VALUES (?, ?, ?, 1, 2, ?, ?, '复核', '张三', 'local', "
            "'2026-10-15T08:00:00', '2026-10-15T08:00:00', 'v1', 5, '{}', '{}', '{}')"
        )

        def adopt(number, old_unit_us, new_unit_us):
            request_key = "calibration-req-" + str(number).zfill(4)
            conn.execute(insert, (format(number, "048x"), template_ref, request_key, old_unit_us, new_unit_us))

        adopt(1, None, 1_440_000_000)
        adopt(2, 1_200_000_000, 0)
        assert [
            tuple(row)
            for row in conn.execute(
                "SELECT old_unit_us, typeof(new_unit_us), new_unit_us FROM WorkbenchCalibrationAdoptions ORDER BY adoption_ref"
            )
        ] == [(None, "integer", 1_440_000_000), (1_200_000_000, "integer", 0)]
        with pytest.raises(
            sqlite3.IntegrityError, match="NOT NULL constraint failed: WorkbenchCalibrationAdoptions.new_unit_us"
        ):
            adopt(3, 1_200_000_000, None)
        for number, (old_unit_us, new_unit_us) in enumerate(((None, 0.5), (None, -1), (1.5, 1)), 4):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                adopt(number, old_unit_us, new_unit_us)


def _context_and_arrival(conn):
    """One batch external operation with its frozen merged-group context, and one material arrival and reviewed row."""
    _cycles(conn)
    conn.execute("INSERT INTO Batches(batch_id, part_no, quantity) VALUES ('BX', 'P', 1)")
    op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, source, supplier_id, ext_us) "
        "VALUES ('BX-ext', 'BX', 1, 'Heat', 'external', 'S', ?)",
        (_TWO_DAYS_US,),
    ).lastrowid
    tpl_id = conn.execute("SELECT id FROM PartOperations WHERE part_no='P' AND seq=1").fetchone()[0]
    tpl_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key=? AND active=1",
        (str(tpl_id),),
    ).fetchone()[0]
    grp_ref = conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='template_external_group' AND entity_key='G' AND active=1"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO BatchExternalContexts(operation_id, part_no, sequence, template_operation_id, template_status, "
        "group_id, start_sequence, end_sequence, merge_mode, total_us, supplier_id, group_ref, "
        "template_operation_ref, origin, captured_at) "
        "VALUES (?, 'P', 1, ?, 'active', 'G', 1, 1, 'merged', ?, 'S', ?, ?, 'template_copy', CURRENT_TIMESTAMP)",
        (op_id, tpl_id, _TWO_DAYS_US, grp_ref, tpl_ref),
    )
    conn.executescript("""INSERT INTO Materials(material_id, name) VALUES ('MAT', 'Steel');
        INSERT INTO BatchMaterials(id, batch_id, material_id, required_micro, reviewed_batch_quantity, quantity_review_required)
            VALUES (1, 'B', 'MAT', 1000000, 5, 0);
        INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, qty_micro) VALUES (1, '2026-10-15', 1000000);""")
    assert conn.execute("SELECT merge_mode, total_us FROM BatchExternalContexts").fetchone()[:] == (
        "merged",
        _TWO_DAYS_US,
    )


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("BatchExternalContexts", "merge_mode", "'Merged'"),
        ("BatchExternalContexts", "merge_mode", "1"),
        ("BatchExternalContexts", "total_us", "0"),
        ("BatchExternalContexts", "total_us", "1.5"),
        ("BatchExternalContexts", "total_us", "'later'"),
        ("BatchMaterialArrivals", "qty_micro", "0"),
        ("BatchMaterialArrivals", "qty_micro", "-1"),
        ("BatchMaterialArrivals", "qty_micro", "1000000000000000"),
        ("BatchMaterialArrivals", "qty_micro", "1.5"),
        ("BatchMaterialArrivals", "qty_micro", "'later'"),
        ("BatchMaterialArrivals", "qty_micro", "NULL"),
        ("BatchMaterialArrivals", "qty_rem", "-1"),
        ("BatchMaterialArrivals", "qty_rem", "1"),
        ("BatchMaterialArrivals", "qty_rem", "1.5"),
        ("BatchMaterialArrivals", "qty_rem", "'later'"),
        ("BatchMaterialArrivals", "qty_den", "0"),
        ("BatchMaterialArrivals", "qty_den", "3"),
        ("BatchMaterialArrivals", "qty_den", "'later'"),
        ("BatchMaterialArrivals", "origin_id", "0"),
        ("BatchMaterialArrivals", "origin_id", "-1"),
        ("BatchMaterialArrivals", "origin_id", "1.5"),
        ("BatchMaterialArrivals", "origin_id", "'later'"),
        ("BatchMaterials", "required_micro", "0"),
        ("BatchMaterials", "required_micro", "-1"),
        ("BatchMaterials", "required_micro", "1000000000000000"),
        ("BatchMaterials", "required_micro", "1.5"),
        ("BatchMaterials", "required_micro", "'later'"),
        ("BatchMaterials", "required_micro", "NULL"),
        ("BatchMaterials", "required_rem", "1"),
        ("BatchMaterials", "required_den", "3"),
        ("BatchMaterials", "available_micro", "-1"),
        ("BatchMaterials", "available_micro", "1000000000000000"),
        ("BatchMaterials", "available_micro", "1.5"),
        ("BatchMaterials", "available_micro", "'later'"),
        ("BatchMaterials", "available_micro", "NULL"),
        ("BatchMaterials", "available_rem", "1"),
        ("BatchMaterials", "available_den", "3"),
        ("BatchMaterials", "reviewed_batch_quantity", "'later'"),
        ("BatchMaterials", "reviewed_batch_quantity", "1.5"),
        ("BatchMaterials", "reviewed_batch_quantity", "-1"),
        ("BatchMaterials", "reviewed_batch_quantity", "9007199254740992"),
        ("BatchMaterials", "reviewed_batch_quantity", "0"),
        ("BatchMaterials", "quantity_review_required", "1"),
        ("BatchMaterials", "quantity_review_required", "2"),
        ("BatchMaterials", "quantity_review_required", "NULL"),
    ],
    ids=[
        "merge-alias",
        "merge-number",
        "zero-cycle",
        "fraction-cycle",
        "text-cycle",
        "zero-arrival",
        "negative-arrival",
        "arrival-beyond-10^15",
        "fraction-arrival",
        "text-arrival",
        "null-arrival",
        "negative-arrival-rem",
        "arrival-rem-ge-den",
        "fraction-arrival-rem",
        "text-arrival-rem",
        "zero-arrival-den",
        "noncanonical-arrival-den",
        "text-arrival-den",
        "zero-origin-id",
        "negative-origin-id",
        "fraction-origin-id",
        "text-origin-id",
        "zero-required",
        "negative-required",
        "required-beyond-10^15",
        "fraction-required",
        "text-required",
        "null-required",
        "required-rem-ge-den",
        "noncanonical-required-den",
        "negative-available",
        "available-beyond-10^15",
        "fraction-available",
        "text-available",
        "null-available",
        "available-rem-ge-den",
        "noncanonical-available-den",
        "text-review",
        "fraction-review",
        "negative-review",
        "review-beyond-2^53",
        "zero-review",
        "review-and-required-mutex",
        "bad-review-flag",
        "null-review-flag",
    ],
)
def test_storage_types_frozen_external_context_and_arrival_quantity(tmp_path, table, column, value):
    """外协上下文冻结的合并方式与整组周期取原外协组的同一值域；物料需求量、已有到料量与分批到料量按精确三整数列
    定型（``micro`` 在 ``[0, 10^15)``、``0 <= rem < den <= 2^53-1`` 且 ``rem > 0 OR den = 1``），``origin_id`` 可空正整数。
    物料核对记下的批次数量取同一规则 1..2**53-1 且与待复核标志互斥。"""
    import sqlite3

    path = str(tmp_path / "contexts.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _context_and_arrival(conn)
        with pytest.raises(sqlite3.IntegrityError, match="(CHECK|NOT NULL) constraint failed"):
            conn.execute("UPDATE " + table + " SET " + column + " = " + value)


@pytest.mark.parametrize(
    ("table", "prefix"),
    [
        ("BatchMaterialArrivals", "qty"),
        ("BatchMaterials", "required"),
        ("BatchMaterials", "available"),
    ],
    ids=["arrival-qty", "material-required", "material-available"],
)
def test_storage_exact_qty_denominator_bound_and_canonical_rem_den(tmp_path, table, prefix):
    """三整数列分母上限 ``DEN_MAX`` 必须在 ``rem > 0`` 时独立验证，避免被 ``rem=0 -> den=1`` 遮蔽。"""
    import sqlite3

    from core.models.exact_qty import DEN_MAX

    path = str(tmp_path / "exact_qty_den.db")
    ensure_schema(path, LOGGER)
    expected_micro = 0 if prefix == "available" else 1_000_000
    update = f"UPDATE {table} SET {prefix}_rem = ?, {prefix}_den = ?"
    with database.get_connection(path) as conn:
        _plan(conn)
        _context_and_arrival(conn)
        conn.execute(update, (1, DEN_MAX))
        stored = conn.execute(f"SELECT {prefix}_micro, {prefix}_rem, {prefix}_den FROM {table}").fetchone()
        assert stored is not None and tuple(stored) == (expected_micro, 1, DEN_MAX)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(update, (1, DEN_MAX + 1))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(update, (0, 3))


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "1.5", "'x'", "9007199254740992", "NULL"],
    ids=["zero", "negative", "fraction", "text", "beyond-2^53", "null"],
)
def test_storage_types_batch_quantity_as_every_writer_admits_it(tmp_path, value):
    """批次数量的每个写入口（表单、文件导入、复制与拆批）都按 ``is_stored_number(integer=True, positive=True)``
    收：整数 1..2**53-1。列上原来没有 CHECK，0、负数、小数和文本都能直接写进库。"""
    import sqlite3

    path = str(tmp_path / "batches.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        with pytest.raises(sqlite3.IntegrityError, match="constraint failed"):
            conn.execute("UPDATE Batches SET quantity = " + value)
        for legal in ("1", "9007199254740991", "'7'"):  # 数字文本按 INTEGER 亲和存成整数
            conn.execute("UPDATE Batches SET quantity = " + legal)
        assert conn.execute("SELECT typeof(quantity), quantity FROM Batches").fetchone()[:] == ("integer", 7)


def test_storage_keeps_every_frozen_context_mode_and_in_range_arrival(tmp_path):
    """两种合并方式、没有外协组时的 NULL、100 年整组周期、精确三整数数量（含亚微份额与上限）、可空正整数 origin_id、
    以及 1 到 2**53-1 的核对批量都收。"""
    path = str(tmp_path / "contexts.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _context_and_arrival(conn)
        for value in ("'separate'", "'merged'", "NULL"):
            conn.execute("UPDATE BatchExternalContexts SET merge_mode = " + value)
        for value in ("1", str(_CYCLE_US_MAX), "NULL"):
            conn.execute("UPDATE BatchExternalContexts SET total_us = " + value)
        for micro, rem, den in (
            (0, 3, 10),
            (333_333, 1, 3),
            (250_000, 0, 1),
            (999_999_999_999_999, 1, 9_007_199_254_740_991),
        ):
            conn.execute(
                "UPDATE BatchMaterialArrivals SET qty_micro = ?, qty_rem = ?, qty_den = ?",
                (micro, rem, den),
            )
            conn.execute(
                "UPDATE BatchMaterials SET required_micro = ?, required_rem = ?, required_den = ?",
                (micro, rem, den),
            )
        for origin_id in (1, None):
            conn.execute("UPDATE BatchMaterialArrivals SET origin_id = ?", (origin_id,))
        for micro, rem, den in (
            (0, 0, 1),
            (0, 3, 10),
            (250_000, 0, 1),
            (999_999_999_999_999, 1, 9_007_199_254_740_991),
        ):
            conn.execute(
                "UPDATE BatchMaterials SET available_micro = ?, available_rem = ?, available_den = ?",
                (micro, rem, den),
            )
        for value in ("1", "9007199254740991"):
            conn.execute(
                "UPDATE BatchMaterials SET reviewed_batch_quantity = " + value + ", quantity_review_required = 0"
            )
        conn.execute("UPDATE BatchMaterials SET reviewed_batch_quantity = NULL, quantity_review_required = 1")
        conn.execute("UPDATE BatchMaterials SET reviewed_batch_quantity = NULL, quantity_review_required = 0")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE PartOperations SET seq = 0 WHERE part_no = 'P'",
        "UPDATE PartOperations SET seq = 1.5 WHERE part_no = 'P'",
        "UPDATE PartOperations SET seq = 'later' WHERE part_no = 'P'",
        "UPDATE PartOperations SET seq = 9007199254740992 WHERE part_no = 'P'",
        "UPDATE ExternalGroups SET start_seq = 0 WHERE group_id = 'G'",
        "UPDATE ExternalGroups SET end_seq = 1.5 WHERE group_id = 'G'",
        "UPDATE ExternalGroups SET start_seq = 3, end_seq = 2 WHERE group_id = 'G'",
        "UPDATE ExternalGroups SET end_seq = 9007199254740992 WHERE group_id = 'G'",
        "UPDATE BatchOperations SET seq = 0 WHERE id = 1",
        "UPDATE BatchOperations SET seq = 1.5 WHERE id = 1",
        "UPDATE BatchOperations SET seq = 'later' WHERE id = 1",
        "UPDATE BatchOperations SET seq = 9007199254740992 WHERE id = 1",
        "UPDATE Schedule SET seq = 0 WHERE id = 1",
        "UPDATE Schedule SET seq = 1.5 WHERE id = 1",
        "UPDATE Schedule SET seq = 9007199254740992 WHERE id = 1",
        "UPDATE BatchExternalContexts SET sequence = 0",
        "UPDATE BatchExternalContexts SET sequence = 1.5",
        "UPDATE BatchExternalContexts SET sequence = 9007199254740992",
        "UPDATE BatchExternalContexts SET start_sequence = 1, end_sequence = NULL",
        "UPDATE BatchExternalContexts SET start_sequence = NULL, end_sequence = 1",
        "UPDATE BatchExternalContexts SET start_sequence = 3, end_sequence = 2",
        "UPDATE BatchExternalContexts SET start_sequence = 0, end_sequence = 1",
        "UPDATE BatchExternalContexts SET start_sequence = 1, end_sequence = 9007199254740992",
    ],
    ids=[
        "part-op-zero",
        "part-op-fraction",
        "part-op-text",
        "part-op-beyond-2^53",
        "ext-group-zero",
        "ext-group-fraction",
        "ext-group-inverted",
        "ext-group-beyond-2^53",
        "batch-op-zero",
        "batch-op-fraction",
        "batch-op-text",
        "batch-op-beyond-2^53",
        "schedule-zero",
        "schedule-fraction",
        "schedule-beyond-2^53",
        "context-seq-zero",
        "context-seq-fraction",
        "context-seq-beyond-2^53",
        "context-half-null-end",
        "context-half-null-start",
        "context-range-inverted",
        "context-start-zero",
        "context-end-beyond-2^53",
    ],
)
def test_storage_types_operation_sequences_and_ordered_ranges(tmp_path, statement):
    """工序号与外协组起止序在 DDL 定型为 1..2**53-1 的正整数且起止有序；2**53-1 与无分组时的双 NULL 照收，2**53 起拒绝。"""
    import sqlite3

    path = str(tmp_path / "sequences.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        _context_and_arrival(conn)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute(statement)
        high = (1 << 53) - 1
        low = high - 1
        conn.execute("UPDATE PartOperations SET seq = ? WHERE part_no = 'P'", (low,))
        conn.execute("UPDATE ExternalGroups SET start_seq = ?, end_seq = ? WHERE group_id = 'G'", (low, high))
        conn.execute("UPDATE BatchOperations SET seq = ? WHERE id = 1", (high,))
        conn.execute("UPDATE Schedule SET seq = ? WHERE id = 1", (high,))
        conn.execute(
            "UPDATE BatchExternalContexts SET sequence = ?, start_sequence = ?, end_sequence = ?",
            (low, low, high),
        )
        assert conn.execute("SELECT start_sequence, end_sequence FROM BatchExternalContexts").fetchone()[:] == (
            low,
            high,
        )
        conn.execute("UPDATE BatchExternalContexts SET start_sequence = NULL, end_sequence = NULL")


@pytest.mark.parametrize(
    "instant",
    [-62135596800000000, -1, 0, 1 << 53, 253402300799999999],
    ids=["datetime-min", "negative", "epoch", "beyond-2^53", "datetime-max"],
)
def test_storage_keeps_every_datetime_instant_as_the_same_exact_integer(tmp_path, instant):
    """时间微秒是有符号时刻：datetime 能表示的都收（负数、零、超过 2**53-1），读回来是同一个精确整数。"""
    path = str(tmp_path / "instants.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute("UPDATE Schedule SET start_us = ?, end_us = ?, is_point_event = 1", (instant, instant))
        stored = conn.execute("SELECT typeof(start_us), start_us, typeof(end_us), end_us FROM Schedule").fetchone()
        assert tuple(stored) == ("integer", instant, "integer", instant)


def test_empty_file_db_bootstraps_current_version_in_single_pass(tmp_path):
    fresh_db = tmp_path / "fresh_single_pass.db"
    fresh_db.touch()
    ensure_schema(str(fresh_db), LOGGER)
    with database.get_connection(str(fresh_db)) as conn:
        version_row = conn.execute("SELECT version FROM SchemaVersion WHERE id = 1").fetchone()
        assert version_row is not None and version_row[0] == CURRENT_SCHEMA_VERSION


def test_storage_types_operation_names(tmp_path):
    """PartOperations/BatchOperations 的 op_type_name 保留引号录入的首尾空格原文但禁空串与纯空白串。"""
    import sqlite3

    path = str(tmp_path / "op_text_checks.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        _plan(conn)
        conn.execute("INSERT INTO PartOperations(part_no, seq, op_type_name) VALUES ('P', 1, 'Turning')")

        conn.execute("UPDATE PartOperations SET op_type_name = ? WHERE part_no = 'P' AND seq = 1", (" A ",))
        assert (
            conn.execute("SELECT op_type_name FROM PartOperations WHERE part_no = 'P' AND seq = 1").fetchone()[0]
            == " A "
        )
        for bad_name in ("", " \u3000 "):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                conn.execute("UPDATE PartOperations SET op_type_name = ? WHERE part_no = 'P' AND seq = 1", (bad_name,))

        conn.execute("UPDATE BatchOperations SET op_type_name = ? WHERE id = 1", (" A ",))
        assert conn.execute("SELECT op_type_name FROM BatchOperations WHERE id = 1").fetchone()[0] == " A "
        for bad_name in ("", " \u3000 "):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                conn.execute("UPDATE BatchOperations SET op_type_name = ? WHERE id = 1", (bad_name,))


def test_storage_keeps_every_operation_group_on_its_own_part(tmp_path):
    """PartOperations(part_no, ext_group_id) 是 ExternalGroups(part_no, group_id) 的复合外键：工序只能挂本零件现存的外协组，
    还挂着成员（含退役工序）的组删不掉；先解绑再删组、整件删除连组带工序级联都照常成功。"""
    import sqlite3

    path = str(tmp_path / "group_fk.db")
    ensure_schema(path, LOGGER)
    with database.get_connection(path) as conn:
        conn.executescript("""INSERT INTO Parts(part_no,part_name) VALUES ('P','Part'),('Q','Other');
            INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq) VALUES ('G','P',1,2),('GQ','Q',1,1);""")
        insert = (
            "INSERT INTO PartOperations(part_no,seq,op_type_name,source,ext_group_id,status) "
            "VALUES (?,?,'HeatTreat','external',?,?)"
        )
        conn.execute(insert, ("P", 1, "G", "active"))
        conn.execute(insert, ("P", 2, "G", "deleted"))
        conn.execute(insert, ("P", 3, None, "active"))
        conn.execute(insert, ("Q", 1, "GQ", "active"))
        for absent_or_other_part in ("MISSING", "GQ"):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
                conn.execute(insert, ("P", 4, absent_or_other_part, "active"))
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
                conn.execute(
                    "UPDATE PartOperations SET ext_group_id = ? WHERE part_no = 'P' AND seq = 3",
                    (absent_or_other_part,),
                )
        for detached_seq in (1, 2):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
                conn.execute("DELETE FROM ExternalGroups WHERE group_id = 'G'")
            conn.execute(
                "UPDATE PartOperations SET ext_group_id = NULL WHERE part_no = 'P' AND seq = ?", (detached_seq,)
            )
        conn.execute("DELETE FROM ExternalGroups WHERE group_id = 'G'")
        conn.execute("DELETE FROM Parts WHERE part_no = 'Q'")
        assert [tuple(row) for row in conn.execute("SELECT part_no, seq FROM PartOperations ORDER BY seq")] == [
            ("P", 1),
            ("P", 2),
            ("P", 3),
        ]
        assert conn.execute("SELECT COUNT(*) FROM ExternalGroups").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_restore_host_status_is_pure_read_and_never_deletes_stale_lock_or_probes_on_invalid_request(
    db_env, tmp_path, monkeypatch
):
    """AOD-27: /restore-host 纯读忽略残留磁盘锁且维护期实时反映不可用，非法方法/查询串先验返 400 不触发动态检查或冷恢复读盘。"""
    import threading
    from pathlib import Path
    from types import SimpleNamespace

    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    from core.infrastructure import maintenance_lock
    from core.services.workbench.facts.system_journal import SystemMaintenanceJournal, system_journal_directory
    from web.bootstrap import factory, workbench_system_restore, workbench_system_restore_recovery
    from web.bootstrap.launcher_paths import current_runtime_owner
    from web.bootstrap.launcher_processes import current_process_executable
    from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
    from web.bootstrap.workbench_run_lifecycle import install_run_lifecycle
    from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime

    scope = str(tmp_path / "launcher-aod27")
    payload = acquire_runtime_lock(
        scope, owner=current_runtime_owner(), exe_path=current_process_executable(), db_path=db_env
    )
    runtime = gate = None
    try:
        monkeypatch.setenv("APS_ENV", "production")
        app = factory.create_app_core()
        gate = app.extensions["workbench_request_lifecycle"]
        runtime = install_run_lifecycle(
            SimpleNamespace(install_run_runtime=install_workbench_run_runtime), app, {"payload": payload}
        )
        controller = app.extensions["workbench_system_restore_host"]

        verify_calls = 0
        lock_calls = 0
        real_verify = controller.verify
        real_has_lock = workbench_system_restore.has_active_maintenance_lock

        def count_verify():
            nonlocal verify_calls
            verify_calls += 1
            return real_verify()

        def count_lock(path):
            nonlocal lock_calls
            lock_calls += 1
            return real_has_lock(path)

        monkeypatch.setattr(controller, "verify", count_verify)
        monkeypatch.setattr(workbench_system_restore, "has_active_maintenance_lock", count_lock)

        client = app.test_client()
        # 非法方法与带查询串的 /restore-host 必须先验 400，0 次触发 verify 与维护锁读取。
        for bad_resp in (
            client.post("/api/workbench/v1/system/restore-host"),
            client.get("/api/workbench/v1/system/restore-host?extra=1"),
        ):
            assert bad_resp.status_code == 400
            assert bad_resp.get_json()["error"]["code"] == "invalid_input"
        assert (verify_calls, lock_calls) == (0, 0)

        # 合法 GET /restore-host：空闲时返回 operations_available=True；维护窗活跃时无阻塞返回 False。
        ok_resp = client.get("/api/workbench/v1/system/restore-host")
        assert ok_resp.status_code == 200
        assert ok_resp.get_json()["data"]["host"]["operations_available"] is True
        assert (verify_calls, lock_calls) == (1, 1)

        entered, release = threading.Event(), threading.Event()

        def hold_window():
            with maintenance_lock.maintenance_window(controller.db_path):
                entered.set()
                assert release.wait(5)

        holder = threading.Thread(target=hold_window, daemon=True)
        holder.start()
        try:
            assert entered.wait(3)
            busy_resp = client.get("/api/workbench/v1/system/restore-host")
            assert busy_resp.status_code == 200
            assert busy_resp.get_json()["data"]["host"]["operations_available"] is False
        finally:
            release.set()
            holder.join(timeout=3)
    finally:
        if runtime is not None:
            assert runtime.shutdown(timeout=15)
        if gate is not None:
            assert gate.shutdown(timeout=15)
        release_runtime_lock(scope, expected_payload=payload)

    # 冷恢复宿主（无应用）：非法方法或带查询串访问 /restore-host 或 /jobs/<ref> 必须先验 400，零读盘。
    cold_db = tmp_path / "cold_aod27.db"
    journal_dir = Path(system_journal_directory(str(cold_db)))
    journal_dir.mkdir(parents=True)
    disk_calls = []

    def forbid_disk(*args, **kwargs):
        disk_calls.append((args, kwargs))
        raise AssertionError("Invalid recovery receipt request must not read journal from disk")

    monkeypatch.setattr(SystemMaintenanceJournal, "scan", forbid_disk)
    monkeypatch.setattr(SystemMaintenanceJournal, "lookup_job", forbid_disk)
    cold_app = workbench_system_restore_recovery.make_workbench_system_restore_recovery_app(
        str(cold_db), str(journal_dir), LOGGER, job_ref=None
    )
    cold_client = Client(cold_app, Response)
    job_ref = "a" * 32
    for bad_resp in (
        cold_client.post("/api/workbench/v1/system/restore-host"),
        cold_client.get("/api/workbench/v1/system/restore-host?x=1"),
        cold_client.post("/api/workbench/v1/system/jobs/" + job_ref),
        cold_client.get("/api/workbench/v1/system/jobs/" + job_ref + "?x=1"),
    ):
        assert bad_resp.status_code == 400
        assert bad_resp.json["error"]["code"] == "invalid_input"
    assert disk_calls == []
