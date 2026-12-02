"""当前正式方案身份判定：最新正式版本标记为当前正式方案，历史版本非当前正式方案，排程引用的批次受删除保护。"""

from __future__ import annotations

import logging
from datetime import date

import pytest

from core.infrastructure.database import ensure_schema, get_connection
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.common.plan_query import SchedulePlanQueryService
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from tests._support.paths import REPO_ROOT
from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_row

SCHEMA_PATH = REPO_ROOT / "schema.sql"
VERSION = 7


def _connect_fresh_schema(tmp_path):
    db_path = tmp_path / "aps.db"
    ensure_schema(str(db_path), logging.getLogger(__name__), schema_path=str(SCHEMA_PATH))
    return get_connection(str(db_path))


def _seed_base(conn) -> None:
    conn.executescript(
        """
        INSERT INTO Machines(machine_id, name, status)
        VALUES ('M-ADOPTED', '正式设备', 'active'), ('M-CANDIDATE', '候选设备', 'active');

        INSERT INTO Operators(operator_id, name, status)
        VALUES ('O-ADOPTED', '正式人员', 'active'), ('O-CANDIDATE', '候选人员', 'active');

        INSERT INTO Parts(part_no, part_name, route_parsed)
        VALUES ('P001', '零件一', 'yes');

        INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status)
        VALUES ('B1', 'P001', '零件一', 1, '2026-05-20', 'normal', 'yes');

        INSERT INTO BatchOperations(id, op_code, batch_id, piece_id, seq, op_type_name, source, setup_hours, unit_hours)
        VALUES (10, 'OP10', 'B1', 'piece-a', 10, '车削', 'internal', 0, 0);
        """
    )
    ensure_history_head(conn, 6, schedule_time="2026-05-04T08:00:00")
    insert_schedule_row(
        conn, 6, 10, "2026-05-04T08:00:00", "2026-05-04T09:00:00",
        schedule_id=70, machine_id="M-ADOPTED", operator_id="O-ADOPTED", lock_status="locked",
    )
    ensure_history_head(conn, 7, schedule_time="2026-05-05T08:00:00")
    insert_schedule_row(
        conn, 7, 10, "2026-05-05T08:00:00", "2026-05-05T09:00:00",
        schedule_id=80, machine_id="M-ADOPTED", operator_id="O-ADOPTED", lock_status="unlocked",
    )


def _seed_db(tmp_path):
    conn = _connect_fresh_schema(tmp_path)
    _seed_base(conn)
    conn.commit()
    return conn


def _is_current_official(conn, version: int) -> bool:
    repo = SchedulePlanQueryRepository(conn)
    row = repo.get_history_row(version)
    assert row is not None
    return SchedulePlanQueryService(repo).resolve_existing_plan(row).is_current_official


def test_current_adopted_plan_identity_is_current_official(tmp_path) -> None:
    conn = _seed_db(tmp_path)
    try:
        assert _is_current_official(conn, VERSION) is True
    finally:
        conn.close()


def test_superseded_history_plan_is_not_current_official(tmp_path) -> None:
    conn = _seed_db(tmp_path)
    try:
        assert _is_current_official(conn, 6) is False
    finally:
        conn.close()


def test_scheduled_batch_deletion_is_rejected_and_preserves_current_official_identity(tmp_path) -> None:
    conn = _seed_db(tmp_path)
    try:
        b1_ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind = 'batch' AND entity_key = 'B1' AND active = 1"
        ).fetchone()[0]
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            with TransactionManager(conn).transaction():
                scope = BatchFactScope(
                    BatchFacts(conn, material_day=date.today().isoformat()),
                    command=True,
                    mode="single_instance",
                    target_ref=b1_ref,
                )
                WorkbenchBatchService(conn).preparation(scope).prepare("delete", {}, b1_ref)
        assert exc_info.value.code == "constraint_conflict"
        assert _is_current_official(conn, VERSION) is True
    finally:
        conn.close()
