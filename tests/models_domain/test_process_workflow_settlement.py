"""工艺确认章结算器：在真实表结构上用真实工艺事实行结算零件章与工序章。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.process.workflow_state import confirmation_stamp
from data.repositories.part_operation_repo import PartOperationRepository

_FACTORY = timezone(timedelta(hours=8))
T1, T2, T3, T4 = (datetime(2026, 12, 3, 8 + hour, 30, tzinfo=_FACTORY) for hour in range(4))
S1, S2, S3, S4 = (confirmation_stamp(moment) for moment in (T1, T2, T3, T4))
_OP_TYPE_NAMES = {"T-TURN": "车削", "T-HEAT": "热处理", "T-PAINT": "喷涂"}


@pytest.fixture
def conn(schema_conn):
    schema_conn.executemany(
        "INSERT INTO OpTypes(op_type_id, name, category) VALUES (?, ?, ?)",
        [("T-TURN", "车削", "internal"), ("T-HEAT", "热处理", "external"), ("T-PAINT", "喷涂", "both")],
    )
    schema_conn.executemany(
        "INSERT INTO Suppliers(supplier_id, name, default_ext_us, status) VALUES (?, ?, ?, 'active')",
        [("S-HEAT", "热处理厂", 3 * DAY_US), ("S-SPARE", "备用厂", 5 * DAY_US)],
    )
    schema_conn.executemany(
        "INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES (?, ?)",
        [("S-HEAT", "T-HEAT"), ("S-SPARE", "T-HEAT")],
    )
    return schema_conn


def _internal(seq, setup: Optional[int] = HOUR_US // 2, unit: Optional[int] = HOUR_US // 4):
    return (seq, "T-TURN", "internal", None, None, None, setup, unit)


def _external(seq, supplier: Optional[str] = "S-HEAT", cycle_us: Optional[int] = 3 * DAY_US, group=None):
    return (seq, "T-HEAT", "external", supplier, cycle_us, group, None, None)


def _add_part(conn, part_no, *operations, groups=()):
    """一件零件、它的合并外协段 ``(段号, 起序, 止序, 总周期微秒, 供应商)`` 与工序；新行不带任何确认章。"""
    conn.execute("INSERT INTO Parts(part_no, part_name) VALUES (?, ?)", (part_no, "零件" + part_no))
    conn.executemany(
        "INSERT INTO ExternalGroups(group_id, part_no, start_seq, end_seq, merge_mode, total_us, supplier_id) "
        "VALUES (?, ?, ?, ?, 'merged', ?, ?)",
        [(group_id, part_no, start, end, total_us, supplier) for group_id, start, end, total_us, supplier in groups],
    )
    conn.executemany(
        "INSERT INTO PartOperations(part_no, seq, op_type_id, op_type_name, source, supplier_id, ext_us, ext_group_id, "
        "setup_us, unit_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(part_no, seq, op_type, _OP_TYPE_NAMES[op_type], *rest) for seq, op_type, *rest in operations],
    )


def _soft_delete(conn, part_no, seq):
    """路线删掉这道工序：走路线写入用的同一个软删写口（只改状态），章交给随后的结算。"""
    (op_id,) = conn.execute("SELECT id FROM PartOperations WHERE part_no=? AND seq=?", (part_no, seq)).fetchone()
    PartOperationRepository(conn).mark_deleted_by_id(op_id)


def _part_stamps(conn, part_no):
    return tuple(
        conn.execute(
            "SELECT route_confirmed_at, source_confirmed_at, hours_confirmed_at FROM Parts WHERE part_no=?", (part_no,)
        ).fetchone()
    )


def _by_seq(conn, part_no):
    return {
        row["seq"]: (row["source_confirmed_at"], row["hours_confirmed_at"])
        for row in conn.execute(
            "SELECT seq, source_confirmed_at, hours_confirmed_at FROM PartOperations WHERE part_no=?", (part_no,)
        )
    }


def _stored(conn, part_no):
    """库里这件零件的章，形状同 ``SettledPart.stamps`` 与 ``SettledPart.operations``。"""
    part = dict(
        conn.execute(
            "SELECT route_confirmed_at, source_confirmed_at, hours_confirmed_at FROM Parts WHERE part_no=?", (part_no,)
        ).fetchone()
    )
    operations = {
        row["id"]: {"source_confirmed_at": row["source_confirmed_at"], "hours_confirmed_at": row["hours_confirmed_at"]}
        for row in conn.execute(
            "SELECT id, source_confirmed_at, hours_confirmed_at FROM PartOperations WHERE part_no=?", (part_no,)
        )
    }
    return part, operations


def _returned(settled, part_no):
    return settled[part_no].stamps, settled[part_no].operations


def _revisions(conn):
    return dict(
        conn.execute(
            "SELECT source_key, revision FROM WorkbenchSourceRevisions WHERE source_key IN ('parts', 'part_operations')"
        ).fetchall()
    )


def test_an_internal_part_with_its_hours_filled_settles_every_stamp_at_once_and_zero_unit_hours_count(conn):
    _add_part(conn, "P1", _internal(10), _internal(20, setup=0, unit=0))

    settled = settle_part_workflows(conn, {"P1"}, now=T1)

    assert _part_stamps(conn, "P1") == (S1, S1, S1)
    assert _by_seq(conn, "P1") == {10: (S1, S1), 20: (S1, S1)}
    assert settled["P1"].flipped
    assert _returned(settled, "P1") == _stored(conn, "P1")


@pytest.mark.parametrize(
    "pending",
    [
        pytest.param(_external(20, supplier=None), id="外协工序还没选供应商"),
        pytest.param((20, "T-PAINT", None, None, None, None, None, None), id="两用工种还没定自制或外协"),
    ],
)
def test_an_operation_waiting_for_a_choice_stops_its_part_at_source(conn, pending):
    _add_part(conn, "P1", _internal(10), pending)

    settled = settle_part_workflows(conn, ["P1"], now=T1)

    assert _part_stamps(conn, "P1") == (S1, None, None)
    assert _by_seq(conn, "P1") == {10: (S1, S1), 20: (None, None)}
    assert _returned(settled, "P1") == _stored(conn, "P1")


def test_merged_segment_members_take_their_hours_from_the_segment_while_a_lone_outsourced_operation_needs_its_cycle(
    conn,
):
    _add_part(
        conn,
        "P1",
        _external(20, cycle_us=None, group="G1"),
        _external(30, cycle_us=None, group="G1"),
        groups=[("G1", 20, 30, 6 * DAY_US, "S-HEAT")],
    )
    _add_part(conn, "P2", _internal(10), _external(20, cycle_us=None))

    settle_part_workflows(conn, ["P1", "P2"], now=T1)

    assert _part_stamps(conn, "P1") == (S1, S1, S1)
    assert _by_seq(conn, "P1") == {20: (S1, S1), 30: (S1, S1)}
    assert _part_stamps(conn, "P2") == (S1, S1, None)
    assert _by_seq(conn, "P2") == {10: (S1, S1), 20: (S1, None)}


_RESTART_SUPPLIER = ["UPDATE Suppliers SET status='active' WHERE supplier_id='S-HEAT'"]


@pytest.mark.parametrize(
    ("withdraw", "restore"),
    [
        pytest.param(
            [
                "UPDATE Suppliers SET status='inactive' WHERE supplier_id='S-HEAT'",
                "INSERT INTO WorkbenchSupplierProfiles(supplier_id, inactive_reason) VALUES ('S-HEAT', 'disabled')",
            ],
            _RESTART_SUPPLIER,
            id="停用后重新启用",
        ),
        pytest.param(
            [
                "UPDATE Suppliers SET status='inactive' WHERE supplier_id='S-HEAT'",
                "INSERT INTO WorkbenchSupplierProfiles(supplier_id, inactive_reason) VALUES ('S-HEAT', 'pending_review')",
            ],
            _RESTART_SUPPLIER,
            id="待复核后重新启用",
        ),
        pytest.param(
            ["DELETE FROM WorkbenchSupplierOpTypes WHERE supplier_id='S-HEAT' AND op_type_id='T-HEAT'"],
            ["INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES ('S-HEAT', 'T-HEAT')"],
            id="撤掉承接工种后加回",
        ),
    ],
)
def test_a_supplier_leaving_clears_both_stamps_of_what_uses_it_and_its_return_stamps_them_again(
    conn, withdraw, restore
):
    _add_part(conn, "P1", _internal(10), _external(20))
    _add_part(conn, "P2", _internal(10))
    settle_part_workflows(conn, ["P1", "P2"], now=T1)
    repo = PartOperationRepository(conn)

    for sql in withdraw:
        conn.execute(sql)
    affected = repo.part_nos_using_suppliers(["S-HEAT"])
    assert affected == ["P1"]
    withdrawn = settle_part_workflows(conn, affected, now=T2)

    assert _part_stamps(conn, "P1") == (S1, None, None)
    assert _by_seq(conn, "P1") == {10: (S1, S1), 20: (None, None)}
    assert withdrawn["P1"].flipped
    assert _returned(withdrawn, "P1") == _stored(conn, "P1")

    for sql in restore:
        conn.execute(sql)
    restored = settle_part_workflows(conn, repo.part_nos_using_suppliers(["S-HEAT"]), now=T3)

    assert _part_stamps(conn, "P1") == (S1, S3, S3)
    assert _by_seq(conn, "P1") == {10: (S1, S1), 20: (S3, S3)}
    assert _returned(restored, "P1") == _stored(conn, "P1")
    assert _part_stamps(conn, "P2") == (S1, S1, S1)


def test_soft_deleted_operations_lose_their_stamps_and_the_part_follows_its_active_operations(conn):
    _add_part(conn, "P1", _internal(10), _external(20, supplier=None), _internal(30))
    settle_part_workflows(conn, ["P1"], now=T1)
    assert _part_stamps(conn, "P1") == (S1, None, None)

    # 删掉唯一待补的工序后，剩下的工序资料都齐，整件当场齐全。
    _soft_delete(conn, "P1", 20)
    settle_part_workflows(conn, ["P1"], now=T2)
    assert _part_stamps(conn, "P1") == (S1, S2, S2)

    _soft_delete(conn, "P1", 30)
    settled = settle_part_workflows(conn, ["P1"], now=T3)
    assert settled["P1"].flipped
    assert _by_seq(conn, "P1") == {10: (S1, S1), 20: (None, None), 30: (None, None)}
    assert _part_stamps(conn, "P1") == (S1, S2, S2)

    _soft_delete(conn, "P1", 10)
    settled = settle_part_workflows(conn, ["P1"], now=T4)
    assert _part_stamps(conn, "P1") == (None, None, None)
    assert _by_seq(conn, "P1") == {10: (None, None), 20: (None, None), 30: (None, None)}
    assert _returned(settled, "P1") == _stored(conn, "P1")


def test_settling_facts_that_already_match_their_stamps_writes_nothing(conn):
    _add_part(conn, "P1")
    changes = conn.total_changes
    settled = settle_part_workflows(conn, ["P1"], now=T1)
    assert conn.total_changes == changes
    assert not settled["P1"].flipped
    assert _returned(settled, "P1") == (
        {"route_confirmed_at": None, "source_confirmed_at": None, "hours_confirmed_at": None},
        {},
    )

    _add_part(conn, "P2", _internal(10), _external(20))
    settle_part_workflows(conn, ["P1", "P2"], now=T2)
    revisions, changes = _revisions(conn), conn.total_changes

    settled = settle_part_workflows(conn, ["P1", "P2"], now=T3)

    assert conn.total_changes == changes
    assert _revisions(conn) == revisions
    assert not settled["P1"].flipped and not settled["P2"].flipped
    assert _part_stamps(conn, "P2") == (S2, S2, S2)
    assert _returned(settled, "P2") == _stored(conn, "P2")


def _settle_reading(conn, part_nos, now):
    """结算这些零件，并记下其间发出的查询语句。"""
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        settled = settle_part_workflows(conn, part_nos, now=now)
    finally:
        conn.set_trace_callback(None)
    return settled, [sql for sql in statements if sql.lstrip().upper().startswith(("SELECT", "WITH"))]


def test_one_settlement_reads_the_templates_and_catalogs_once_however_many_parts_it_settles(conn):
    _add_part(conn, "P1", _internal(10), _external(20))
    _add_part(conn, "P2", _internal(10, unit=None), _external(20, supplier="S-SPARE"))
    _add_part(
        conn,
        "P3",
        _external(10, cycle_us=None, group="G3"),
        _external(20, cycle_us=None, group="G3"),
        groups=[("G3", 10, 20, 4 * DAY_US, "S-HEAT")],
    )

    _settled, one_part_reads = _settle_reading(conn, ["P1"], T1)
    settled, three_part_reads = _settle_reading(conn, ["P1", "P2", "P3"], T2)

    assert one_part_reads and len(three_part_reads) == len(one_part_reads)
    assert not settled["P1"].flipped and settled["P2"].flipped and settled["P3"].flipped
    assert _part_stamps(conn, "P1") == (S1, S1, S1)
    assert _part_stamps(conn, "P2") == (S2, S2, None)
    assert _by_seq(conn, "P2") == {10: (S2, None), 20: (S2, S2)}
    assert _part_stamps(conn, "P3") == (S2, S2, S2)
    for part_no in ("P1", "P2", "P3"):
        assert _returned(settled, part_no) == _stored(conn, part_no)


def test_reference_queries_name_each_part_whose_active_operations_use_the_supplier_or_op_type(conn):
    _add_part(conn, "P1", _internal(10), _external(20))
    _add_part(conn, "P2", _external(10), _external(20))
    _add_part(conn, "P3", _external(10, supplier="S-SPARE"))
    _add_part(conn, "P4", _internal(10), _external(20))
    _soft_delete(conn, "P4", 20)
    repo = PartOperationRepository(conn)

    assert sorted(repo.part_nos_using_suppliers(["S-HEAT"])) == ["P1", "P2"]
    assert sorted(repo.part_nos_using_suppliers(["S-HEAT", "S-SPARE"])) == ["P1", "P2", "P3"]
    assert sorted(repo.part_nos_using_op_types(["T-TURN"])) == ["P1", "P4"]
    assert repo.part_nos_using_op_types(["T-PAINT"]) == []
