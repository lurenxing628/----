"""Overdue calculations preserve source identity and exact microsecond delays."""

from __future__ import annotations

import logging
from datetime import datetime

from core.infrastructure.database import get_connection
from core.services.common.plan_query import SchedulePlanQueryService
from core.services.workbench.facts.delivery_projection import project_overdue_entries
from core.shared.local_datetime import datetime_to_us
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests._support.paths import REPO_ROOT
from tests._support.sqlite_connection import ensure_schema
from tests.workbench.wb_catalog_support import ensure_history_head, insert_schedule_rows

SCHEMA_PATH = REPO_ROOT / "schema.sql"
VERSION = 11
AS_OF_TIME = "2026-05-05 12:00:00"


def _connect(tmp_path):
    db_path = tmp_path / "aps.db"
    ensure_schema(str(db_path), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    return get_connection(str(db_path))


def _seed_base(conn) -> None:
    conn.executescript(
        """
        INSERT INTO Machines(machine_id, name, status)
        VALUES ('M1', '设备一', 'active'), ('M2', '设备二', 'active');

        INSERT INTO Operators(operator_id, name, status)
        VALUES ('O1', '人员一', 'active'), ('O2', '人员二', 'active');

        INSERT INTO Parts(part_no, part_name)
        VALUES ('P001', '零件一'), ('P002', '零件二'), ('P003', '零件三');

        INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status)
        VALUES
          ('B_SCHEDULED', 'P001', '零件一', 1, '2026-05-03', 'urgent', 'partial'),
          ('B_UNSCHEDULED', 'P002', '零件二', 1, '2026-05-03', 'normal', 'yes'),
          ('B_OK', 'P003', '零件三', 1, '2026-05-20', 'normal', 'yes');

        INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_name, source, setup_us, unit_us)
        VALUES
          (10, 'OP-S-10', 'B_SCHEDULED', 10, '车削', 'internal', 3600000000, 0),
          (20, 'OP-S-20', 'B_SCHEDULED', 20, '钻孔', 'internal', 3600000000, 0),
          (30, 'OP-U-10', 'B_UNSCHEDULED', 10, '铣削', 'internal', 3600000000, 0),
          (40, 'OP-OK-10', 'B_OK', 10, '磨削', 'internal', 3600000000, 0);
        """
    )
    ensure_history_head(
        conn,
        11,
        schedule_time="2026-05-04T08:00:00",
    )
    insert_schedule_rows(
        conn,
        11,
        [
            {
                "id": 110,
                "op_id": 10,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-05-04T08:00:00",
                "end_time": "2026-05-04T09:00:00",
            },
            {
                "id": 120,
                "op_id": 20,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-05-04T10:00:00",
                "end_time": "2026-05-04T11:00:00",
            },
            {
                "id": 140,
                "op_id": 40,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-05-04T08:00:00",
                "end_time": "2026-05-04T09:00:00",
            },
        ],
    )


def _seed_db(tmp_path):
    conn = _connect(tmp_path)
    _seed_base(conn)
    conn.commit()
    return conn


def test_overdue_official_source_remains_strict(tmp_path):
    conn = _seed_db(tmp_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        repo = SchedulePlanQueryRepository(conn)
        resolution = SchedulePlanQueryService(repo).resolve_existing_plan(repo.get_history_row(VERSION))
        rows = repo.list_overdue_base_rows(version=resolution.version)
        scheduled = next(row for row in rows if row["batch_id"] == "B_SCHEDULED")
        assert (scheduled["finish_us"], scheduled["finish_basis"]) == (
            datetime_to_us(datetime(2026, 5, 4, 11, 0)),
            "planned",
        )
    finally:
        conn.close()


def test_overdue_allow_points_recognizes_zero_duration_point_event_batches(tmp_path):
    conn = _seed_db(tmp_path)
    try:
        conn.executescript(
            """
            INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status)
            VALUES
              ('B_PURE_POINT', 'P001', '零件一', 1, '2026-05-03', 'normal', 'yes'),
              ('B_TAIL_POINT', 'P002', '零件二', 1, '2026-05-03', 'normal', 'yes');

            INSERT INTO BatchOperations(id, op_code, batch_id, seq, op_type_name, source, setup_us, unit_us)
            VALUES
              (50, 'OP-PP-10', 'B_PURE_POINT', 10, '检验', 'internal', 0, 0),
              (60, 'OP-TP-10', 'B_TAIL_POINT', 10, '车削', 'internal', 3600000000, 0),
              (70, 'OP-TP-20', 'B_TAIL_POINT', 20, '终检', 'internal', 0, 0);
            """
        )
        insert_schedule_rows(
            conn,
            11,
            [
                {
                    "id": 150,
                    "op_id": 50,
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "start_time": "2026-05-04T12:00:00",
                    "end_time": "2026-05-04T12:00:00",
                },
                {
                    "id": 160,
                    "op_id": 60,
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "start_time": "2026-05-04T08:00:00",
                    "end_time": "2026-05-04T09:00:00",
                },
                {
                    "id": 170,
                    "op_id": 70,
                    "machine_id": "M1",
                    "operator_id": "O1",
                    "start_time": "2026-05-04T15:30:00",
                    "end_time": "2026-05-04T15:30:00",
                },
            ],
        )
        conn.commit()
        repo = SchedulePlanQueryRepository(conn)
        resolution = SchedulePlanQueryService(repo).resolve_existing_plan(repo.get_history_row(VERSION))
        rows = repo.list_overdue_base_rows(version=resolution.version)
        by_batch = {row["batch_id"]: row for row in rows}
        assert len(rows) == 5 and len(by_batch) == 5
        assert by_batch["B_PURE_POINT"]["finish_us"] == datetime_to_us(datetime(2026, 5, 4, 12, 0))
        assert by_batch["B_TAIL_POINT"]["finish_us"] == datetime_to_us(datetime(2026, 5, 4, 15, 30))

        entries = project_overdue_entries(rows, as_of=datetime.fromisoformat(AS_OF_TIME))
        items = [entry for entry, _raw, _b, _d in entries]
        assert len(items) == 4
        assert {item["batch_id"]: (item["bucket_label"], item["delay_hours"]) for item in items} == {
            "B_PURE_POINT": ("预计超期", 12),
            "B_SCHEDULED": ("预计超期", 11),
            "B_TAIL_POINT": ("预计超期", 15.5),
            "B_UNSCHEDULED": ("未排程超期", 36),
        }
        assert all(
            raw["batch_id"] == entry["batch_id"] and delay_us is not None for entry, raw, _b, delay_us in entries
        )
    finally:
        conn.close()


def test_overdue_entries_preserve_exact_microsecond_delay():
    as_of = datetime(2026, 5, 5, 12, 0, 0)
    # 两条超期批次均约 1.00 小时（2 位小数均为 1.0），精确微秒相差 14 秒
    rows = [
        {
            "batch_ref": "ref-small",
            "batch_id": "B_SMALL",
            "part_no": "P1",
            "part_name": "零件1",
            "quantity": 1,
            "due_date": "2026-05-03",
            "finish_us": datetime_to_us(datetime(2026, 5, 4, 1, 0, 1)),
            "finish_basis": "planned",
            "in_active_chassis": True,
        },
        {
            "batch_ref": "ref-large",
            "batch_id": "B_LARGE",
            "part_no": "P1",
            "part_name": "零件1",
            "quantity": 1,
            "due_date": "2026-05-03",
            "finish_us": datetime_to_us(datetime(2026, 5, 4, 1, 0, 15)),
            "finish_basis": "planned",
            "in_active_chassis": True,
        },
    ]
    entries = project_overdue_entries(rows, as_of=as_of)
    assert len(entries) == 2
    by_id = {entry["batch_id"]: (entry, raw, bucket, delay_us) for entry, raw, bucket, delay_us in entries}
    assert by_id["B_SMALL"][0]["delay_hours"] == 1.0
    assert by_id["B_LARGE"][0]["delay_hours"] == 1.0
    assert by_id["B_LARGE"][3] > by_id["B_SMALL"][3]
    assert by_id["B_LARGE"][1]["batch_ref"] == "ref-large"
