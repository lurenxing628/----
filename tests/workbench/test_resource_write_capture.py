"""Resource commands capture their targets and relations without whole-table reads."""

import pytest

from core.errors import BusinessError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from data.repositories.base_repo import BaseRepository
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import (
    identity_for,
    resource_database,  # noqa: F401
)


def test_single_update_reads_a_bounded_number_of_rows_and_keeps_name_uniqueness(resource_conn, monkeypatch):
    conn = resource_conn
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES(?,?)", [(f"UNRELATED-{i}", f"machine {i}") for i in range(401)])
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES(?,?)", [(f"UNRELATED-{i}", f"operator {i}") for i in range(401)])
    conn.commit()
    identity = identity_for(conn, "machine")
    assert identity is not None
    reader = WorkbenchResourceQueryService(conn, "machine")
    normalized = reader.domain.normalize_input("update", {"label": "changed"})
    reads, original = [], BaseRepository.fetchall

    def captured(repo, sql, params=None):
        rows = original(repo, sql, params)
        reads.append((sql, len(rows)))
        return rows

    monkeypatch.setattr(BaseRepository, "fetchall", captured)
    with TransactionManager(conn).transaction():
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state("machine", preparation.current("machine", identity).entity_key)
        outcome = reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation))
    assert outcome.result == "committed"
    assert sum(amount for _sql, amount in reads) < 20
    assert not any("FROM Operators" in sql for sql, _amount in reads)
    assert not any("FROM Machines ORDER BY" in sql or "kind IN (" in sql for sql, _amount in reads)
    reads.clear()
    single_reads = []
    orig_fetchone = BaseRepository.fetchone

    def captured_one(repo, sql, params=None):
        row = orig_fetchone(repo, sql, params)
        single_reads.append(sql)
        return row

    monkeypatch.setattr(BaseRepository, "fetchone", captured_one)
    with reader.read_snapshot(capture_fingerprint=False) as scope:
        assert scope.detail(identity.ref).identity.entity_key == identity.entity_key
    assert sum("FROM WorkbenchEntityRefs AS refs CROSS JOIN Machines AS source" in sql for sql in single_reads) == 1
    assert not any("FROM WorkbenchEntityRefs WHERE active=1 AND ref IN (" in sql for sql, _amount in reads)
    assert not any("SELECT * FROM Machines WHERE" in sql for sql, _amount in reads)
    with TransactionManager(conn).transaction(), pytest.raises(BusinessError):
        reader = WorkbenchResourceQueryService(conn, "op_type")
        identity = identity_for(conn, "op_type")
        assert identity is not None
        normalized = reader.domain.normalize_input("update", {"label": "OT2"})
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state("op_type", preparation.current("op_type", identity).entity_key)
        reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation))


def test_scoped_preparation_batches_selected_refs_and_rechecks_in_the_next_transaction(resource_conn):
    conn = resource_conn
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES(?,?)", [(f"SELECTED-{i}", f"machine {i}") for i in range(401)])
    conn.commit()
    refs = [row[0] for row in conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key LIKE 'SELECTED-%'")]
    reader = WorkbenchResourceQueryService(conn, "machine")
    with TransactionManager(conn).transaction():
        preparation = reader.preparation(refs=refs)
        assert len(preparation.facts.raw_lookup("machine", "machine_id")) == 401
        old = preparation.identity("machine", refs[0])
    conn.execute("UPDATE Machines SET name='changed' WHERE machine_id=?", (old.entity_key,))
    conn.commit()
    with TransactionManager(conn).transaction(), pytest.raises(WorkbenchCommandRejected) as error:
        reader.preparation(refs=[old.ref]).current("machine", old)
    assert error.value.code == "stale_write"


@pytest.mark.parametrize("kind,code,op_type", (("machine", "M1", "EXT"), ("supplier", "S1", "OT2")))
def test_selected_relationships_keep_category_and_deleted_identity_rejections(resource_conn, kind, code, op_type):
    conn = resource_conn
    reader = WorkbenchResourceQueryService(conn, kind)
    identity, mismatched = identity_for(conn, kind, code), identity_for(conn, "op_type", op_type)
    assert identity is not None and mismatched is not None
    normalized = reader.domain.normalize_input("update", {"relationships": {"op_type_refs": [mismatched.ref]}})
    with TransactionManager(conn).transaction(), pytest.raises(WorkbenchCommandRejected) as error:
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state(kind, preparation.current(kind, identity).entity_key)
        reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation))
    assert error.value.code == "constraint_conflict"


def test_undeclared_operator_skills_stay_undeclared_until_skill_refs_are_sent(resource_conn):
    conn = resource_conn
    empty_op = identity_for(conn, "operator", "EMPTY")
    assert empty_op is not None

    # Historical operator with skills_declared=0 and empty skills:
    # 1) Updating remark without skill_refs keeps skills_declared=0;
    # 2) Explicit empty skill_refs (e.g. file import "清除") declares skills_declared=1.
    op_reader = WorkbenchResourceQueryService(conn, "operator")
    normalized_op = op_reader.domain.normalize_input(
        "update", {"fields": {"remark": "keep-fallback"}}
    )
    with TransactionManager(conn).transaction():
        preparation = op_reader.preparation_for("update", normalized_op, ref=empty_op.ref)
        checked = preparation.state("operator", preparation.current("operator", empty_op).entity_key)
        outcome = op_reader.domain.apply_prepared(op_reader.domain.prepare("update", normalized_op, checked, preparation))
    assert outcome.result == "committed"
    profile_row = conn.execute(
        "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='EMPTY'"
    ).fetchone()
    assert profile_row is None or profile_row[0] == 0

    empty_op = identity_for(conn, "operator", "EMPTY")
    assert empty_op is not None
    normalized_clear = op_reader.domain.normalize_input(
        "update", {"relationships": {"skill_refs": []}}
    )
    with TransactionManager(conn).transaction():
        preparation = op_reader.preparation_for("update", normalized_clear, ref=empty_op.ref)
        checked = preparation.state("operator", preparation.current("operator", empty_op).entity_key)
        clear_outcome = op_reader.domain.apply_prepared(op_reader.domain.prepare("update", normalized_clear, checked, preparation))
    assert clear_outcome.result == "committed"
    declared_row = conn.execute(
        "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='EMPTY'"
    ).fetchone()
    assert declared_row is not None and declared_row[0] == 1


@pytest.mark.parametrize("replace", (False, True))
def test_permission_confirm_replaces_or_clears_operator_machines(resource_conn, replace):
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "M2", "name": "replacement"})
    conn.commit()
    operator = identity_for(conn, "operator")
    replacement = identity_for(conn, "machine", "M2")
    assert operator is not None and replacement is not None
    service = WorkbenchOperatorMachinePermissions(conn)
    desired = ([{"machine_ref": replacement.ref, "skill_level": "normal", "is_primary": "yes"}]
               if replace else [])
    actual = service.preview(operator.ref, desired)
    with TransactionManager(conn).transaction():
        result = service.confirm(actual)
    assert result.result == "committed"
    assert [tuple(row) for row in conn.execute("SELECT machine_id FROM OperatorMachine WHERE operator_id='O1'")] == (
        [("M2",)] if replace else [])


def test_selected_relation_export_preview_and_bulk_create_avoid_unbounded_identity_queries(resource_conn):
    from core.services.workbench.resource.files import WorkbenchResourceFileService
    from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
    from tests.workbench.resource_file_support import confirm, file_bytes

    conn = resource_conn
    operator = identity_for(conn, "operator", "O1")
    assert operator is not None
    reader = WorkbenchResourceQueryService(conn, "operator")
    relation_files = WorkbenchRelationFileService(conn, "operator_machine", reader=reader)
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        with reader.read_snapshot() as scope:
            arguments, count = relation_files.preview_export(
                scope, "selected", request=ResourcePageRequest(kind="operator"), selected_refs=[operator.ref])
    finally:
        conn.set_trace_callback(None)
    selects = [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 3
    assert arguments["selected_refs"] == [operator.ref] and count == 1

    rows = [(f"OT-BULK-{i:02d}", f"Bulk {i}") for i in range(5)]
    content = file_bytes(rows, headers=("编号", "名称"))
    file_service = WorkbenchResourceFileService(conn, "op_type")
    preview = file_service.preview_import(content, file_format="csv", mode="upsert", category="internal")
    trace.clear()
    conn.set_trace_callback(trace.append)
    try:
        outcome = confirm(conn, "op_type", preview)
    finally:
        conn.set_trace_callback(None)
    assert outcome["result"] == "committed"
    assert len(outcome["data"]["rows"]) == 5
    assert all(item["entity_ref"] for item in outcome["data"]["rows"])
    assert sum("FROM WorkbenchEntityRefs WHERE kind =" in sql and "AND entity_key =" in sql for sql in trace) == 0
    assert sum("FROM WorkbenchEntityRefs WHERE kind =" in sql and "AND active = 1 AND entity_key IN (" in sql for sql in trace) == 1
