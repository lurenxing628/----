"""配置快照读取与缺失配置拒绝。"""

from __future__ import annotations

import logging
from dataclasses import asdict

import pytest

from core.errors import ValidationError
from core.infrastructure.database import ensure_schema, get_connection
from core.models.schedule_config_runtime_fields import list_runtime_config_fields
from core.services.scheduler.calendar.admin import CalendarAdmin
from core.services.scheduler.config.config_field_spec import list_config_fields
from core.services.scheduler.config.config_snapshot import build_schedule_config_snapshot
from data.repositories.config_repo import ConfigRepository
from tests._support.calendar_normalization import work_calendar_normalization_context
from tests._support.paths import REPO_ROOT
from web.bootstrap.schedule_config import bootstrap_schedule_config

SCHEMA_PATH = REPO_ROOT / "schema.sql"
_LOGGER = logging.getLogger(__name__)


def _stored_snapshot(conn):
    """Build the snapshot from stored ScheduleConfig rows, as the run preflight reads them."""
    rows = [dict(row) for row in conn.execute("SELECT config_key, config_value FROM ScheduleConfig ORDER BY rowid")]
    return build_schedule_config_snapshot(rows=rows)


@pytest.fixture()
def config_store(tmp_path):
    test_db = tmp_path / "aps_config_field_spec.db"
    ensure_schema(str(test_db), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    conn = get_connection(str(test_db))
    try:
        bootstrap_schedule_config(conn, logger=_LOGGER)
        yield conn, ConfigRepository(conn), test_db
    finally:
        conn.close()


def test_config_snapshot_matches_registered_fields_and_defaults(config_store) -> None:
    conn, repo, _database = config_store
    snap = _stored_snapshot(conn)
    assert snap.graph_analysis_mode == "on"
    assert snap.time_budget_seconds == 10
    assert repo.get_value("objective") == "min_overdue"
    runtime_keys = {spec.key for spec in list_runtime_config_fields()}
    page_keys = {spec.key for spec in list_config_fields()}
    assert runtime_keys == page_keys and len(runtime_keys) == 14
    # 工序图只登记分析方式：普通链与分件准入边在构造上无环，没有环处置开关；精细计算的图派工权重是固定网格，不从配置读。
    assert {key for key in runtime_keys if key.startswith("graph_")} == {"graph_analysis_mode"}
    # The two admitted fields scheduling never reads stay out of the run snapshot.
    assert set(asdict(snap)) == runtime_keys - {"ready_weight", "holiday_default_efficiency"}


def test_bootstrap_preserves_saved_configuration_across_restart(config_store) -> None:
    conn, repo, _database = config_store
    repo.set_batch([("time_budget_seconds", "75", None)])
    conn.commit()
    rows_before = [tuple(row) for row in conn.execute("SELECT * FROM ScheduleConfig ORDER BY config_key")]
    bootstrap_schedule_config(conn, logger=_LOGGER)
    assert _stored_snapshot(conn).time_budget_seconds == 75
    assert [tuple(row) for row in conn.execute("SELECT * FROM ScheduleConfig ORDER BY config_key")] == rows_before


def test_build_schedule_config_snapshot_rejects_missing_repo_fields() -> None:
    with pytest.raises(ValidationError) as exc_info:
        build_schedule_config_snapshot(rows=[])

    assert exc_info.value.field == "sort_strategy"


def test_calendar_reads_only_its_holiday_efficiency(config_store) -> None:
    conn, repo, _database = config_store
    repo.set_batch(
        [
            ("sort_strategy", "damaged-unrelated-setting", None),
            ("holiday_default_efficiency", "0.65", None),
        ]
    )
    conn.commit()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        admin = CalendarAdmin(conn)
        calendar = admin.build_work_calendar_from_payload(
            {
                "date": "2026-10-01",
                "day_type": "holiday",
                "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
            },
            context=work_calendar_normalization_context(conn),
        )
        admin.repo.upsert_many([calendar])
        conn.commit()
    finally:
        conn.set_trace_callback(None)
    assert calendar.efficiency == 0.65
    reads = [sql for sql in statements if "SELECT" in sql.upper() and "ScheduleConfig" in sql]
    assert len(reads) == 1 and "holiday_default_efficiency" in reads[0]
    assert repo.get_value("sort_strategy") == "damaged-unrelated-setting"


@pytest.mark.parametrize("raw_value", [None, "NaN", "0"])
def test_calendar_rejects_missing_or_invalid_holiday_efficiency(config_store, raw_value) -> None:
    conn, repo, _database = config_store
    if raw_value is None:
        conn.execute("DELETE FROM ScheduleConfig WHERE config_key = 'holiday_default_efficiency'")
    else:
        repo.set_batch([("holiday_default_efficiency", raw_value, None)])
    conn.commit()
    admin = CalendarAdmin(conn)
    with pytest.raises(ValidationError) as rejected:
        admin.build_work_calendar_from_payload(
            {
                "date": "2026-10-01",
                "day_type": "holiday",
                "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}],
            },
            context=work_calendar_normalization_context(conn),
        )
    assert rejected.value.field == "holiday_default_efficiency"
    assert conn.execute("SELECT COUNT(*) FROM WorkCalendar").fetchone()[0] == 0


def test_demo_configuration_uses_registered_fields_and_one_batch_write(config_store, monkeypatch) -> None:
    from tools.wufenchang_demo.blueprint import demo_blueprint
    from tools.wufenchang_demo.builder import _configure

    conn, repo, database = config_store
    values = demo_blueprint()["config_patch"]
    writes = []
    original_set_batch = ConfigRepository.set_batch

    def record_batch_write(target, updates):
        writes.append(list(updates))
        original_set_batch(target, writes[-1])

    monkeypatch.setattr(ConfigRepository, "set_batch", record_batch_write)
    _configure(database, values)
    assert len(writes) == 1 and {key for key, _value, _description in writes[0]} == set(values)
    snapshot = _stored_snapshot(conn)
    assert snapshot.time_budget_seconds == values["time_budget_seconds"]
    assert snapshot.algo_mode == values["algo_mode"]

    before = [tuple(row) for row in conn.execute("SELECT * FROM ScheduleConfig ORDER BY config_key")]
    with pytest.raises(ValidationError):
        _configure(database, {"time_budget_seconds": 45, "objective": "invalid-objective"})
    assert len(writes) == 1
    assert [tuple(row) for row in conn.execute("SELECT * FROM ScheduleConfig ORDER BY config_key")] == before
