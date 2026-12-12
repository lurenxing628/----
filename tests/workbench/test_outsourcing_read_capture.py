"""Snapshot source capture preserves exact instance rules and evaluates registered members once."""

import json
from collections import Counter

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.dashboard.external import load_external
from core.services.workbench.dashboard.external_handling import DashboardExternalHandling
from core.services.workbench.dashboard.facts import DashboardFacts
from core.services.workbench.dashboard.policy import read_stored
from core.services.workbench.outsourcing.source import RegisteredTarget, WorkbenchOutsourcingSourceService
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository
from tests.workbench.dashboard_external_handling_support import (
    external_handling_case as _handling_case,  # noqa: F401
)
from tests.workbench.dashboard_external_support import (
    external_case as _external_case,  # noqa: F401
)
from tests.workbench.dashboard_support import NOW
from tests.workbench.dashboard_support import (
    dashboard_case as _dashboard_case,  # noqa: F401
)


def _resolved(source, target):
    try:
        return source.load_facts(target)
    except WorkbenchCommandRejected as exc:
        return exc.code, str(exc), exc.status


def _same_sources(source, targets):
    expected = [
        _resolved(source.capture([target]), target)
        for target in targets
    ]
    captured = source.capture(targets)
    assert [_resolved(captured, target) for target in targets] == expected
    return captured


@pytest.mark.parametrize("history", (False, True))
def test_detail_and_history_capture_all_receipt_operations_once(
    external_handling_case, history, monkeypatch
):
    case, conn = external_handling_case, external_handling_case.conn
    ref = case.register(merged=True)
    reader = case.shipments.reader
    validated_targets = []
    bound = []
    original_validate = WorkbenchOutsourcingSourceService.registered_target

    def counted_validate(self, target):
        validated_targets.append(tuple(target["operation_refs"]))
        return original_validate(self, target)

    monkeypatch.setattr(
        WorkbenchOutsourcingSourceService, "registered_target", counted_validate
    )
    monkeypatch.setattr(
        RegisteredTarget,
        "scoped_source",
        lambda *_a, **_kw: pytest.fail("detail/history pure reads must not build scoped sources"),
    )
    queries = []
    with reader.read_snapshot():
        conn.set_trace_callback(queries.append)
        try:
            result = (
                reader.history(ref, as_of=NOW, bind_snapshot=bound.append)
                if history
                else reader.detail(ref, as_of=NOW, bind_snapshot=bound.append)
            )
        finally:
            conn.set_trace_callback(None)
    assert "content" not in result
    assert result["item"]["source_state"] == "current"
    assert len(result["item"]["target"]["operations"]) == 2
    assert "source_resolution" not in result["item"]["target"]
    assert len(validated_targets) == 1 and len(validated_targets[0]) == 2
    assert not any("identity_json" in sql for sql in queries), queries
    assert len(bound) == 1 and set(bound[0]) == {"revisions"}
    assert sum("CROSS JOIN WorkbenchPlanSourceRefs AS r" in sql for sql in queries) == 1, queries
    assert sum("CROSS JOIN WorkbenchEntityRefs AS r" in sql for sql in queries) == 1, queries
    assert not any("FROM WorkbenchOutsourcingMembers WHERE operation_ref IN" in sql for sql in queries), queries
    assert not any("JOIN WorkbenchOutsourcingReceipts r" in sql for sql in queries), queries
    assert not any(
        "WorkbenchOutsourcingOperationOrigins" in sql
        or "WorkbenchOutsourcingSourceConfirmations" in sql
        or "source_facts_json" in sql
        for sql in queries
    )
    assert sum('CROSS JOIN "BatchOperations" AS source' in sql for sql in queries) == 1, queries
    assert not any(
        "LEFT JOIN" in sql
        for sql in queries
        if "WorkbenchEntityRefs AS r" in sql or "WorkbenchPlanSourceRefs AS r" in sql
    ), queries
    if history:
        assert len(result["history"]["items"]) == 1
        assert not any("SELECT COUNT(*) FROM WorkbenchOutsourcingFacts" in sql for sql in queries), queries
    else:
        assert not any("WorkbenchOutsourcingFacts" in sql for sql in queries)


def test_snapshot_capture_preserves_instance_rules_and_single_registered_evaluation(
    external_handling_case, monkeypatch
):
    case, conn = external_handling_case, external_handling_case.conn
    source = WorkbenchOutsourcingSourceService(conn)
    target = case.shipments.payload(merged=True)["target"]
    with case.shipments.reader.read_snapshot():
        before = _same_sources(source, [target])
        assert "source_resolution" not in before.load_facts(target)["public"]

    ref = case.register(merged=True)
    reader = case.shipments.reader
    with reader.read_snapshot():
        registered = reader.admitted_receipt(ref)[0]["target"]
        captured = _same_sources(source, [registered])
        expected_registered = captured.load_facts(registered)
        assert "source_resolution" not in expected_registered["public"]
        # The captured projection may execute no SQL and may not fill misses from the live repository.
        captured_queries = []
        conn.set_trace_callback(captured_queries.append)
        try:
            assert _resolved(captured, registered) == expected_registered
            assert captured.repo.operation("not-a-captured-key") is None
            assert captured.repo.active_entity("not-a-captured-key", "batch") is None
        finally:
            conn.set_trace_callback(None)
        assert captured_queries == []
        selected_queries = []
        conn.set_trace_callback(selected_queries.append)
        targets_data = reader.targets(
            batch_ref=target["batch_ref"], bind_snapshot=lambda _content: None
        )
        conn.set_trace_callback(None)
        assert all("source_resolution" not in item for item in targets_data["items"])
        assert not any(sql.startswith("PRAGMA table_info") for sql in selected_queries)
        batch_entity_sqls = [
            sql
            for sql in selected_queries
            if "FROM WorkbenchEntityRefs r" in sql and 'CROSS JOIN "Batches" s' in sql
        ]
        assert len(batch_entity_sqls) == 1, selected_queries
        assert not any('SELECT * FROM "Batches"' in sql for sql in selected_queries), selected_queries
        batch_eqp = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + batch_entity_sqls[0]).fetchall()]
        assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in batch_eqp), batch_eqp
        assert any("sqlite_autoindex_Batches_1 (batch_id=?)" in step for step in batch_eqp), batch_eqp
        assert not any("SCAN " in step for step in batch_eqp), batch_eqp

    validate_calls = Counter()
    scoped_calls = Counter()
    original_validate = WorkbenchOutsourcingSourceService.registered_target
    original_scoped = RegisteredTarget.scoped_source

    def counted_validate(self, target):
        validate_calls[tuple(target["operation_refs"])] += 1
        return original_validate(self, target)

    def counted_scoped(self):
        scoped_calls[tuple(self.target["operation_refs"])] += 1
        return original_scoped(self)

    monkeypatch.setattr(WorkbenchOutsourcingSourceService, "registered_target", counted_validate)
    monkeypatch.setattr(RegisteredTarget, "scoped_source", counted_scoped)
    with reader.read_snapshot():
        facts = DashboardFacts(conn, NOW).load()
        changed = conn.total_changes
        result, receipts = load_external(conn, NOW, facts)
        stored, _ = read_stored(WorkbenchDashboardRepository(conn))
        DashboardExternalHandling(conn).read(receipts, stored)
        assert conn.total_changes == changed
        assert validate_calls[tuple(registered["operation_refs"])] == 1
        assert scoped_calls[tuple(registered["operation_refs"])] == 1
        assert len(validate_calls) == 1 and len(scoped_calls) == 1
        assert result["completed_unregistered_count"] == 0
        assert result["receipt_count"] == result["current_receipt_count"] == 1


def test_targets_page_slices_before_source_projection_and_binds_revisions(
    external_handling_case, monkeypatch
):
    case, conn = external_handling_case, external_handling_case.conn
    conn.executemany(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES (?,'XB1',?,'XT1','Heat treatment','external','XS1',2)",
        [(f"OP-PAGE-{idx:03d}", 100 + idx) for idx in range(50)],
    )
    conn.commit()
    reader = case.shipments.reader
    validated_targets = []
    original_validate = WorkbenchOutsourcingSourceService.registered_target

    def counted_validate(self, target):
        validated_targets.append(tuple(target["operation_refs"]))
        return original_validate(self, target)

    monkeypatch.setattr(
        WorkbenchOutsourcingSourceService, "registered_target", counted_validate
    )
    monkeypatch.setattr(
        RegisteredTarget,
        "scoped_source",
        lambda *_a, **_kw: pytest.fail("targets/receipts pure reads must not build scoped sources"),
    )
    target_bound = []
    target_queries = []
    with reader.read_snapshot():
        conn.set_trace_callback(target_queries.append)
        try:
            paged = reader.targets(number=1, size=20, bind_snapshot=target_bound.append)
        finally:
            conn.set_trace_callback(None)
    target_validated = list(validated_targets)
    case.register(merged=True)
    validated_targets.clear()
    receipt_bound = []
    with reader.read_snapshot():
        listed = reader.receipts(number=1, size=20, as_of=NOW, bind_snapshot=receipt_bound.append)
    receipt_validated = list(validated_targets)
    assert "content" not in paged and "content" not in listed
    assert len(paged["items"]) == 20
    assert paged["page"]["total"] == 53
    assert target_validated == []
    assert len(receipt_validated) == 1 and len(receipt_validated[0]) == 2
    assert all("source_resolution" not in item for item in paged["items"])
    assert sum("WHERE o.id IN (SELECT value FROM json_each(" in sql for sql in target_queries) == 1
    assert len(target_bound) == 1 and set(target_bound[0]) == {"revisions"}
    assert len(receipt_bound) == 1 and set(receipt_bound[0]) == {"revisions"}


def test_receipts_list_paginates_in_sql_and_reads_only_current_page_rows(
    external_handling_case, monkeypatch
):
    from data.repositories.workbench_outsourcing_repo import WorkbenchOutsourcingRepository

    case, conn = external_handling_case, external_handling_case.conn
    conn.executemany(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES (?,'XB1',?,'XT1','Heat treatment','external','XS1',2)",
        [(f"XO{idx}", idx) for idx in range(4, 11)],
    )
    conn.commit()
    for idx in range(1, 11):
        case.register(index=idx)
    reader = case.shipments.reader
    repo_header_decode_calls = []
    orig_repo_header = WorkbenchOutsourcingRepository._header

    def counted_repo_header(row, members):
        repo_header_decode_calls.append(row["outsourcing_ref"])
        return orig_repo_header(row, members)

    monkeypatch.setattr(
        WorkbenchOutsourcingRepository, "_header", staticmethod(counted_repo_header)
    )
    queries = []
    with reader.read_snapshot():
        conn.set_trace_callback(queries.append)
        try:
            unmatched = reader.receipts(
                status="returned", number=1, size=20, as_of=NOW, bind_snapshot=lambda _content: None
            )
        finally:
            conn.set_trace_callback(None)
    assert unmatched["items"] == [] and unmatched["page"]["total"] == 0
    assert repo_header_decode_calls == []
    assert not any("WorkbenchOutsourcingFacts" in sql for sql in queries)
    assert not any("WorkbenchOutsourcingMembers" in sql for sql in queries)
    assert not any("LIMIT " in sql and "WorkbenchOutsourcingReceipts" in sql for sql in queries)

    queries.clear()
    with reader.read_snapshot():
        conn.set_trace_callback(queries.append)
        try:
            empty_page = reader.receipts(
                status="awaiting", number=10, size=2, as_of=NOW, bind_snapshot=lambda _content: None
            )
        finally:
            conn.set_trace_callback(None)
    assert empty_page["items"] == [] and empty_page["page"]["total"] == 10
    assert repo_header_decode_calls == []
    assert not any("WorkbenchOutsourcingFacts" in sql for sql in queries)
    assert not any("WorkbenchOutsourcingMembers" in sql for sql in queries)

    queries.clear()
    with reader.read_snapshot():
        conn.set_trace_callback(queries.append)
        try:
            paged = reader.receipts(
                status="awaiting", number=2, size=2, as_of=NOW, bind_snapshot=lambda _content: None
            )
        finally:
            conn.set_trace_callback(None)
    page_refs = [item["outsourcing_ref"] for item in paged["items"]]
    all_refs = [
        row[0]
        for row in conn.execute(
            "SELECT outsourcing_ref FROM WorkbenchOutsourcingReceipts ORDER BY outsourcing_ref"
        )
    ]
    assert paged["page"]["total"] == 10 and page_refs == all_refs[2:4]
    assert repo_header_decode_calls == page_refs
    assert not any("WorkbenchOutsourcingFacts" in sql for sql in queries)
    assert not any("identity_json" in sql for sql in queries)
    assert (
        sum(
            "FROM WorkbenchOutsourcingReceipts WHERE confirmed_state != 'returned' "
            "ORDER BY outsourcing_ref LIMIT 2 OFFSET 2" in sql
            for sql in queries
        )
        == 1
    )
    assert sum("FROM WorkbenchOutsourcingMembers WHERE outsourcing_ref IN" in sql for sql in queries) == 1


def test_dashboard_deferred_scoped_projection_skips_unretained_returned_receipts_without_extra_sql(
    external_handling_case, monkeypatch
):
    from core.shared.strict_json import canonical_json
    from tests.workbench.dashboard_support import follow

    case, conn = external_handling_case, external_handling_case.conn
    long_remark = "备" * 5000
    conn.executemany(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES (?,'XB1',?,'XT1','Heat treatment','external','XS1',2)",
        [("XO4", 4), ("XO5", 5)],
    )
    conn.execute("UPDATE Batches SET remark=? WHERE batch_id='XB1'", (long_remark,))
    conn.execute("UPDATE Suppliers SET remark=? WHERE supplier_id='XS1'", (long_remark,))
    conn.commit()

    # Register XO4 first, record a dashboard handling transition on it, then mark it returned:
    # it stays retained on the dashboard via saved handling state.
    ref_handled_returned = case.register(index=4)
    handled_item = next(
        row
        for row in case.read()[0]["items"]
        if row["category"] == "external"
        and row["source"]["outsourcing_ref"] == ref_handled_returned
    )
    case.command(handled_item, follow(), key="deferred-scoped-handled-returned")
    case.returned(ref_handled_returned)

    # Register two returned receipts without handling (unretained) and one awaiting receipt (retained); XO5 stays unregistered.
    ref_returned_1 = case.register(index=1)
    case.returned(ref_returned_1)
    ref_returned_2 = case.register(index=2)
    case.returned(ref_returned_2)
    ref_awaiting = case.register(index=3)

    validate_counts = Counter()
    resolve_counts = Counter()
    scoped_targets = []
    post_capture_sql = []
    orig_validate = WorkbenchOutsourcingSourceService.registered_target
    orig_resolve = WorkbenchOutsourcingSourceService._resolve_raw
    orig_scoped = RegisteredTarget.scoped_source

    def tracked_validate(self, target):
        key = tuple(target["operation_refs"])
        validate_counts[key] += 1
        start = len(dashboard_queries)
        result = orig_validate(self, target)
        post_capture_sql.extend(dashboard_queries[start:])
        return result

    def tracked_resolve(self, target):
        resolve_counts[tuple(target["operation_refs"])] += 1
        return orig_resolve(self, target)

    def tracked_scoped(self):
        scoped_targets.append(tuple(self.target["operation_refs"]))
        start = len(dashboard_queries)
        result = orig_scoped(self)
        post_capture_sql.extend(dashboard_queries[start:])
        return result

    monkeypatch.setattr(WorkbenchOutsourcingSourceService, "registered_target", tracked_validate)
    monkeypatch.setattr(WorkbenchOutsourcingSourceService, "_resolve_raw", tracked_resolve)
    monkeypatch.setattr(RegisteredTarget, "scoped_source", tracked_scoped)

    dashboard_queries = []
    with case.shipments.reader.read_snapshot():
        facts = DashboardFacts(conn, NOW).load()
        conn.set_trace_callback(dashboard_queries.append)
        try:
            summary, receipts = load_external(conn, NOW, facts)
            stored, _ = read_stored(WorkbenchDashboardRepository(conn))
            observations, _ = DashboardExternalHandling(conn).read(receipts, stored)
        finally:
            conn.set_trace_callback(None)

    assert not any("WorkbenchOutsourcingFacts" in sql for sql in dashboard_queries)
    assert not any("identity_json" in sql for sql in dashboard_queries)
    assert not any("FROM WorkbenchOutsourcingMembers WHERE operation_ref IN" in sql for sql in dashboard_queries)
    unreg_sql = [
        sql
        for sql in dashboard_queries
        if "FROM BatchOperations o" in sql and "OperationExecutionStates oes" in sql
    ]
    assert len(unreg_sql) == 1
    assert "NOT EXISTS (SELECT 1 FROM WorkbenchOutsourcingMembers m WHERE m.operation_ref = r.ref)" in unreg_sql[0]
    assert "COALESCE(" not in unreg_sql[0]
    plan_lines = [
        row["detail"]
        for row in conn.execute("EXPLAIN QUERY PLAN " + unreg_sql[0].replace("LIMIT ?", "LIMIT 20001"))
    ]
    plan_text = "\n".join(plan_lines)
    assert "idx_wb_outsourcing_external_ops" in plan_text, plan_text
    assert "SCAN TABLE OperationExecutionStates" not in plan_text and "SCAN oes" not in plan_text, plan_text
    assert "USE TEMP B-TREE" not in plan_text, plan_text

    op_ref = case.shipments.operation_ref
    assert dict(validate_counts) == {
        (op_ref("XO1"),): 1,
        (op_ref("XO2"),): 1,
        (op_ref("XO3"),): 1,
        (op_ref("XO4"),): 1,
    }
    assert sum(validate_counts.values()) == 4
    # 处置签票直接用核对时解析好的来源事实：每张回执的登记目标只解析一次。
    assert resolve_counts == validate_counts

    assert set(scoped_targets) == {(op_ref("XO3"),), (op_ref("XO4"),)}
    assert len(scoped_targets) == 2
    assert post_capture_sql == []
    assert {item["anchor_ref"] for item, _, _ in observations} == {
        ref_awaiting,
        ref_handled_returned,
    }
    for item, _, _ in observations:
        assert "_facts" not in item and "source_revision" in item["_guard"]
        revision = item["_guard"]["source_revision"]
        assert set(revision) == {"latest_fact_ref", "identity", "revisions"}
        assert set(revision["revisions"]) == {"batch", "part", "supplier", "operations"}
        serialized = canonical_json(revision)
        assert long_remark not in serialized and "备" * 10 not in serialized
        assert len(serialized.encode("utf-8")) < 2048

    # Mutating Batches.remark advances entity revision and invalidates the compact external write_token.
    awaiting_item = next(
        row
        for row in case.read()[0]["items"]
        if row["category"] == "external"
        and row["source"]["outsourcing_ref"] == ref_awaiting
    )
    conn.execute("UPDATE Batches SET remark='updated short remark' WHERE batch_id='XB1'")
    conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as stale_exc:
        case.command(awaiting_item, follow(), key="deferred-scoped-stale-after-batch-remark")
    assert stale_exc.value.code == "stale_write"


def test_sql_pagination_filters_and_member_batch_drift_without_legacy_tables(
    external_handling_case,
):
    case, conn = external_handling_case, external_handling_case.conn
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_date,ready_status) "
        "VALUES ('xb1','XP1','Part',5,'2026-09-11','2026-09-01','yes')"
    )
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('XO-LOWER','xb1',1,'XT1','Special Nitriding','external','XS1',2)"
    )
    conn.commit()

    ref_overdue = case.register(index=1)
    ref_returned = case.register(index=2)
    case.returned(ref_returned)
    ref_future = case.register(index=3, planned="2026-09-12T12:00:00")
    reader = case.shipments.reader
    xb1_upper_ref = case.shipments.entity_ref("batch", "XB1")

    with reader.read_snapshot():
        # Exact batch_ref filter uses index range + binary equality without mixing 'xb1' into 'XB1'.
        xb1_targets = reader.targets(
            batch_ref=xb1_upper_ref, bind_snapshot=lambda _content: None
        )
        assert [row["business_code"] for row in xb1_targets["items"]] == ["XO1", "XO2", "XO3"]
        searched = reader.targets(query="nitriding", bind_snapshot=lambda _content: None)
        assert [row["business_code"] for row in searched["items"]] == ["XO-LOWER"]
        empty_targets = reader.targets(query="nonexistent-op", bind_snapshot=lambda _content: None)
        assert empty_targets["items"] == [] and empty_targets["page"]["total"] == 0

        overdue_page = reader.receipts(status="overdue", as_of=NOW, bind_snapshot=lambda _content: None)
        returned_page = reader.receipts(status="returned", as_of=NOW, bind_snapshot=lambda _content: None)
        awaiting_page = reader.receipts(status="awaiting", as_of=NOW, bind_snapshot=lambda _content: None)
        assert [row["outsourcing_ref"] for row in overdue_page["items"]] == [ref_overdue]
        assert [row["outsourcing_ref"] for row in returned_page["items"]] == [ref_returned]
        assert {row["outsourcing_ref"] for row in awaiting_page["items"]} == {
            ref_overdue,
            ref_future,
        }


def test_targets_check_operation_refs_returns_four_statuses_and_excludes_snapshot_scope(external_handling_case):
    """MINOR 3：GET /outsourcing/targets 支持 check_operation_refs 返回四态 checked_operations，不进入分页票 scope。"""
    from flask import Blueprint, Flask, g

    from web.routes.workbench.outsourcing import register_outsourcing_routes
    from web.runtime_host import install_wall_clock

    case, conn = external_handling_case, external_handling_case.conn
    op1 = case.shipments.operation_ref("XO1")
    op2 = case.shipments.operation_ref("XO2")
    op3 = case.shipments.operation_ref("XO3")
    missing_ref = "d" * 48
    receipt_ref = case.register(index=2)
    conn.execute("UPDATE BatchOperations SET source='internal', supplier_id=NULL WHERE op_code='XO3'")
    conn.commit()

    app = Flask(__name__)
    install_wall_clock(app, lambda: NOW)
    bp = Blueprint("outsourcing_check_test", __name__)
    register_outsourcing_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    client = app.test_client()
    base = client.get("/api/workbench/v1/outsourcing/targets", query_string={"size": 1})
    assert base.status_code == 200, base.get_json()
    base_body = base.get_json()
    assert "checked_operations" not in base_body["data"]
    token = base_body["meta"]["snapshot_ref"]

    checked_resp = client.get(
        "/api/workbench/v1/outsourcing/targets",
        query_string={
            "size": 1,
            "page": 2,
            "snapshot_ref": token,
            "check_operation_refs": ",".join((op1, op2, op3, missing_ref, op1)),
        },
    )
    assert checked_resp.status_code == 200, checked_resp.get_json()
    checked_body = checked_resp.get_json()
    assert checked_body["meta"]["snapshot_ref"] == token
    checked = checked_body["data"]["checked_operations"]
    assert [entry["operation_ref"] for entry in checked] == [op1, op2, op3, missing_ref]
    assert [entry["status"] for entry in checked] == ["eligible", "registered", "not_external", "missing"]
    assert checked[0]["item"]["operation_ref"] == op1 and checked[0]["item"]["can_register"] is True
    assert checked[0]["outsourcing_ref"] is None
    assert checked[1]["item"]["operation_ref"] == op2 and checked[1]["item"]["can_register"] is False
    assert checked[1]["outsourcing_ref"] == receipt_ref
    assert checked[2]["item"] is None and checked[2]["outsourcing_ref"] is None
    assert checked[3]["item"] is None and checked[3]["outsourcing_ref"] is None

    for bad in ("", "bad-ref", ",".join(["a" * 48] * 201)):
        bad_resp = client.get(
            "/api/workbench/v1/outsourcing/targets",
            query_string={"check_operation_refs": bad},
        )
        assert bad_resp.status_code == 400 and bad_resp.get_json()["error"]["code"] == "invalid_input"


def test_external_op_without_supplier_keeps_batch_and_part_and_reports_ineligible_in_check_refs(
    external_handling_case,
):
    """R5-MAJ2 + R5-MIN17：缺供应商的外协工序仍固定返回非空 batch/part 与 supplier_missing 问题，
    且 check_operation_refs 对未登记但不可登记的工序返回 status='ineligible'。"""
    from flask import Blueprint, Flask, g

    from web.routes.workbench.outsourcing import register_outsourcing_routes
    from web.runtime_host import install_wall_clock

    case, conn = external_handling_case, external_handling_case.conn
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('XO-NOSUP','XB1',9,'XT1','Heat treatment','external',NULL,2)"
    )
    conn.commit()
    nosup_ref = case.shipments.operation_ref("XO-NOSUP")

    with case.shipments.reader.read_snapshot():
        targets = case.shipments.reader.targets(bind_snapshot=lambda _content: None)
    nosup_item = next(item for item in targets["items"] if item["operation_ref"] == nosup_ref)
    assert nosup_item["batch"] is not None and nosup_item["batch"]["business_code"] == "XB1"
    assert nosup_item["part"] is not None and nosup_item["part"]["business_code"] == "XP1"
    assert nosup_item["supplier"] is None
    assert nosup_item["can_register"] is False
    assert any(problem["code"] == "supplier_missing" for problem in nosup_item["issues"])

    app = Flask(__name__)
    install_wall_clock(app, lambda: NOW)
    bp = Blueprint("outsourcing_ineligible_test", __name__)
    register_outsourcing_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    resp = app.test_client().get(
        "/api/workbench/v1/outsourcing/targets",
        query_string={"check_operation_refs": nosup_ref},
    )
    assert resp.status_code == 200, resp.get_json()
    [checked] = resp.get_json()["data"]["checked_operations"]
    assert checked["operation_ref"] == nosup_ref
    assert checked["status"] == "ineligible"
    assert checked["outsourcing_ref"] is None
    assert checked["item"]["can_register"] is False
    assert checked["item"]["batch"]["business_code"] == "XB1"
    assert checked["item"]["part"]["business_code"] == "XP1"
    assert any(problem["code"] == "supplier_missing" for problem in checked["item"]["issues"])


def test_capture_entities_uses_ref_unique_index_even_after_analyze(external_handling_case):
    """R2-MIN-3：外协 _capture_entities 通过 json_each CROSS JOIN WorkbenchEntityRefs(ref=?) 点查并去重，ANALYZE 后零类别范围扫。"""
    import json

    from data.repositories.workbench_outsourcing_source_repo import _CAPTURE_ENTITIES_SQL

    case, conn = external_handling_case, external_handling_case.conn
    for index in range(1, 51):
        conn.execute("INSERT INTO Suppliers(supplier_id,name,status) VALUES (?,?, 'active')", (f"XS-EXTRA-{index}", f"Sup {index}"))
    conn.execute("ANALYZE")
    conn.commit()

    eqp = [
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + _CAPTURE_ENTITIES_SQL,
            (json.dumps(["a" * 48, "b" * 48]),),
        ).fetchall()
    ]
    assert any("sqlite_autoindex_WorkbenchEntityRefs_1 (ref=?)" in step for step in eqp), eqp
    assert not any(
        "idx_workbench_refs_kind" in step or "SCAN r" in step or "SCAN WorkbenchEntityRefs" in step
        for step in eqp
    ), eqp

    source = WorkbenchOutsourcingSourceService(conn)
    target = case.shipments.payload(merged=False)["target"]
    second_target = {**target, "operation_refs": [case.shipments.operation_ref("XO2")]}
    traced = []
    with case.shipments.reader.read_snapshot():
        conn.set_trace_callback(traced.append)
        try:
            captured = source.capture([target, second_target])
        finally:
            conn.set_trace_callback(None)
        assert captured.load_facts(target)["public"]["batch"]["business_code"] == "XB1"
    entity_queries = [
        sql for sql in traced if "CROSS JOIN WorkbenchEntityRefs AS r ON r.ref = j.value" in sql
    ]
    assert len(entity_queries) == 1, traced
    # 两个 target 共享同一 batch_ref 与 supplier_ref，去重后只绑定 2 个唯一 ref。
    assert entity_queries[0].count('"' + target["batch_ref"] + '"') == 1
    assert entity_queries[0].count('"' + target["supplier_ref"] + '"') == 1


def test_outsourcing_first_read_failures_issue_no_orphan_tokens_and_update_skips_member_requery(
    external_handling_case, monkeypatch
):
    """R4-MIN-6 + R4-OD-10b：外协详情、历史、指定批次目标首读 404/413 零签票，续读旧票先保 409；
    已有外协单预览/确认不再重查 WorkbenchOutsourcingMembers。"""
    from flask import Blueprint, Flask, g

    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import outsourcing as outsourcing_route
    from web.routes.workbench.outsourcing import register_outsourcing_routes
    from web.runtime_host import install_wall_clock

    case, conn = external_handling_case, external_handling_case.conn
    receipt_ref = case.register(merged=True)
    conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_date) "
        "VALUES ('XB-DEL','XP1','Part',2,'2026-09-11','2026-09-01')"
    )
    conn.commit()
    del_batch_ref = case.shipments.entity_ref("batch", "XB-DEL")

    app = Flask(__name__)
    install_wall_clock(app, lambda: NOW)
    bp = Blueprint("outsourcing_orphan_token_test", __name__)
    register_outsourcing_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = conn

    client = app.test_client()
    ok_targets = client.get("/api/workbench/v1/outsourcing/targets", query_string={"batch_ref": del_batch_ref})
    assert ok_targets.status_code == 200
    old_batch_token = ok_targets.get_json()["meta"]["snapshot_ref"]

    conn.execute("DELETE FROM Batches WHERE batch_id='XB-DEL'")
    conn.commit()

    # 1) 旧票续读先返回 409 snapshot_stale，高于批次删除 404。
    stale_targets = client.get(
        "/api/workbench/v1/outsourcing/targets",
        query_string={"batch_ref": del_batch_ref, "snapshot_ref": old_batch_token},
    )
    assert stale_targets.status_code == 409 and stale_targets.get_json()["error"]["code"] == "snapshot_stale"

    # 2) 无票首读 404（已删批次目标、不存在回执详情与历史）及 413 超限均零签发孤儿票。
    read_tokens = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    missing_ref = "e" * 48
    for url, qs in (
        ("/api/workbench/v1/outsourcing/targets", {"batch_ref": del_batch_ref}),
        (f"/api/workbench/v1/outsourcing/receipts/{missing_ref}", {}),
        (f"/api/workbench/v1/outsourcing/receipts/{missing_ref}/history", {}),
    ):
        r404 = client.get(url, query_string=qs)
        assert r404.status_code == 404, (url, r404.get_json())
    with monkeypatch.context() as mp:
        mp.setattr(outsourcing_route, "MAX_BYTES", 64)
        r413 = client.get(f"/api/workbench/v1/outsourcing/receipts/{receipt_ref}")
    assert r413.status_code == 413
    assert set(read_tokens) == before_tokens

    # 3) 已有外协单修改预览与确认直接沿用已读 header 成员，不重查 WHERE operation_ref IN。
    update_payload = {
        "outsourcing_ref": receipt_ref,
        "declared_operator": "Return clerk",
        "arrival_quantity": 10,
        "arrival_at": "2026-09-09T15:00:00",
        "sync_production_report": False,
    }
    traced = []
    conn.set_trace_callback(traced.append)
    try:
        preview = case.shipments.preview(update_payload)
        confirmed = case.shipments.confirm(preview)
    finally:
        conn.set_trace_callback(None)
    assert confirmed["result"] == "committed"
    assert not any("FROM WorkbenchOutsourcingMembers WHERE operation_ref IN" in sql for sql in traced), traced

    # 4) 已有外协单不重造成员列表（snapshot["memberships"] is None）；临界精确字节上限下首读与续读均为 200。
    from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService

    cmd_svc = WorkbenchOutsourcingCommandService(
        conn,
        clock=lambda: NOW,
        context_factory=lambda _sub, _act, snap: snap,
    )
    reconfirm = {"outsourcing_ref": receipt_ref, "declared_operator": "Return clerk"}
    assert cmd_svc.preview(reconfirm, now=NOW)["write_context"]["memberships"] is None

    baseline_detail = client.get(f"/api/workbench/v1/outsourcing/receipts/{receipt_ref}")
    assert baseline_detail.status_code == 200
    exact_len = len(baseline_detail.data)
    client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_exact:
        mp_exact.setattr(outsourcing_route, "MAX_BYTES", exact_len)
        first_exact = client.get(f"/api/workbench/v1/outsourcing/receipts/{receipt_ref}")
        assert first_exact.status_code == 200 and len(first_exact.data) == exact_len
        follow_exact = client.get(
            f"/api/workbench/v1/outsourcing/receipts/{receipt_ref}",
            query_string={"snapshot_ref": first_exact.get_json()["meta"]["snapshot_ref"]},
        )
        assert follow_exact.status_code == 200 and len(follow_exact.data) == exact_len
    client.application.extensions.pop(_EXTENSION_KEY, None)
    with monkeypatch.context() as mp_tight:
        mp_tight.setattr(outsourcing_route, "MAX_BYTES", exact_len - 1)
        tight_resp = client.get(f"/api/workbench/v1/outsourcing/receipts/{receipt_ref}")
    assert tight_resp.status_code == 413
    assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {})


def test_outsourcing_source_facts_deliver_strong_joined_refs_without_active_ref_recheck(
    external_handling_case,
):
    """R6-OD-10：捕获事实直交强关联 batch_ref / part_ref，清理 active_ref / _active_ref 与 identity_missing 死分支。"""
    from data.repositories.workbench_outsourcing_source_repo import WorkbenchOutsourcingSourceFacts

    assert "active_ref" not in WorkbenchOutsourcingSourceFacts.__dict__
    assert "_active_ref" not in WorkbenchOutsourcingSourceService.__dict__

    case, conn = external_handling_case, external_handling_case.conn
    ref = case.register(merged=True)
    source = WorkbenchOutsourcingSourceService(conn)
    with case.shipments.reader.read_snapshot():
        target = case.shipments.reader.admitted_receipt(ref)[0]["target"]
        captured = source.capture([target], include_memberships=True)
        facts_repo = captured.repo
        batch_part = facts_repo.batch_part(target["batch_ref"])
        assert batch_part is not None and batch_part["row"]["part_no"] == "XP1"
        assert len(batch_part["identity"]["ref"]) == 48
        for op_ref_val in target["operation_refs"]:
            op_row = facts_repo.operation(op_ref_val)
            assert op_row is not None and op_row["batch_ref"] == target["batch_ref"]
        members = facts_repo.memberships(target["operation_refs"])
        assert [m["operation_ref"] for m in members] == list(target["operation_refs"])


def test_dashboard_external_gap_counts_are_mutually_exclusive_and_grouped(external_handling_case):
    """P11：已完工未见外协单对账缺口与已登记外协单来源待核对严格互斥；未到期且未完工的未登记外协不污染缺口。"""
    from types import SimpleNamespace

    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from tests.workbench.plan_catalog_support import insert_schedule_row

    case, conn = external_handling_case, external_handling_case.conn
    conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('XO4','XB1',4,'XT1','Heat treatment','external',NULL,2)"
    )
    xo3_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code='XO3'").fetchone()[0]
    insert_schedule_row(conn, 1, xo3_id, "2026-09-08T08:00:00", "2026-09-09T18:00:00", supplier_id="XS1")
    conn.commit()
    # XO1 登记后把源工序改成 internal 使已登记外协单来源待核对；XO2 正常登记保持有效；
    # XO3 通过真实报工接口整道完工却无外协收发单 -> completed_unregistered 对账缺口；XO4 未排产未完工 -> 不污染缺口。
    stale_receipt_ref = case.register(index=1)
    valid_receipt_ref = case.register(index=2)
    xo3_ref = case.shipments.operation_ref("XO3")
    xo3_task_ref = conn.execute("SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (xo3_id,)).fetchone()[0]
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    WorkbenchProductionReportService(conn, clock=lambda: NOW).execute(
        "create",
        xo3_task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-10T09:00:00",
            "completed_quantity": 10,
            "remark": "external completed without receipt",
        },
        request_key="capture-ext-gap-real-report-01",
        admit_context=lambda *_: noop,
    )
    conn.execute("UPDATE BatchOperations SET source='internal', supplier_id=NULL WHERE op_code='XO1'")
    conn.commit()

    with case.shipments.reader.read_snapshot():
        facts = DashboardFacts(conn, NOW).load()
        mixed, _ = load_external(conn, NOW, facts)

    assert mixed["receipt_count"] == 2
    assert mixed["current_receipt_count"] == 1
    assert mixed["completed_unregistered_count"] == 1
    assert mixed["source_gap_count"] == 1
    assert mixed["unknown_count"] == mixed["completed_unregistered_count"] + mixed["source_gap_count"] == 2
    assert mixed["risk_count"] is None
    assert mixed["evaluation_gap_groups"] == [
        {"kind": "completed_unregistered", "label": "已完工未见外协单", "unit": "道", "count": 1},
        {"kind": "receipt_source_gap", "label": "已登记外协单来源待核对", "unit": "单", "count": 1},
    ]
    gaps_by_ref = {row["source_ref"]: row for row in mixed["evaluation_gaps"]}
    assert set(gaps_by_ref) == {stale_receipt_ref, xo3_ref}
    assert gaps_by_ref[stale_receipt_ref]["kind"] == "receipt_source_gap"
    assert gaps_by_ref[xo3_ref]["kind"] == "completed_unregistered"
    assert gaps_by_ref[xo3_ref]["code"] == "completed_without_outsourcing_receipt"
    assert valid_receipt_ref not in gaps_by_ref

    # 恢复 XO1 后仅剩已完工未见外协单：source_gap_count 归零，evaluation_gap_groups 只列非空组。
    conn.execute("UPDATE BatchOperations SET source='external', supplier_id='XS1' WHERE op_code='XO1'")
    conn.commit()
    with case.shipments.reader.read_snapshot():
        facts = DashboardFacts(conn, NOW).load()
        completed_only, _ = load_external(conn, NOW, facts)
    assert completed_only["receipt_count"] == completed_only["current_receipt_count"] == 2
    assert completed_only["completed_unregistered_count"] == 1
    assert completed_only["source_gap_count"] == 0
    assert completed_only["unknown_count"] == 1
    assert completed_only["evaluation_gap_groups"] == [
        {"kind": "completed_unregistered", "label": "已完工未见外协单", "unit": "道", "count": 1},
    ]

    # 补登记 XO3 后两类缺口均归零（XO4 虽未登记但既未到期也未完工，不计入缺口）。
    case.register(index=3)
    with case.shipments.reader.read_snapshot():
        facts = DashboardFacts(conn, NOW).load()
        clean, _ = load_external(conn, NOW, facts)
    assert clean["completed_unregistered_count"] == 0
    assert clean["source_gap_count"] == 0
    assert clean["unknown_count"] == 0
    assert clean["evaluation_gaps"] == []
    assert clean["evaluation_gap_groups"] == []
    assert clean["risk_count"] == clean["known_risk_count"]


def test_receipts_query_searches_sealed_origin_and_merged_members_without_duplicates_and_binds_snapshot(
    external_handling_case, monkeypatch
):
    """外协主列表 query 基于封存 origin_json + 成员 EXISTS 单谓词：多成员合并单不因 JOIN 翻倍，
    历史来源删除后封存单仍可搜，且 query 纳入分页快照票绑定与超长/空字节拒绝。"""
    from tests.workbench.outsourcing_support import api as outsourcing_api
    from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, _restore

    case, conn = external_handling_case, external_handling_case.conn
    merged_ref = case.register(merged=True, declared_operator="王经办")
    single_ref = case.register(index=3)
    client = outsourcing_api(case.shipments, monkeypatch)

    # 1. 多成员合并单按共用工种名搜索绝不重复，且 COUNT 与分页项一致。
    res = client.get("/api/workbench/v1/outsourcing/receipts?query=Heat")
    assert res.status_code == 200
    body = res.get_json()
    assert body["data"]["page"]["total"] == 2
    assert {row["outsourcing_ref"] for row in body["data"]["items"]} == {merged_ref, single_ref}

    # 按第二道成员工序编码搜合并单：精确返回 1 条。
    res_op2 = client.get("/api/workbench/v1/outsourcing/receipts?query=XO2")
    assert res_op2.status_code == 200
    body_op2 = res_op2.get_json()
    assert body_op2["data"]["page"]["total"] == 1
    assert [row["outsourcing_ref"] for row in body_op2["data"]["items"]] == [merged_ref]

    # 按经办人搜索。
    res_op = client.get("/api/workbench/v1/outsourcing/receipts?query=王经办")
    assert res_op.status_code == 200
    assert [row["outsourcing_ref"] for row in res_op.get_json()["data"]["items"]] == [merged_ref]

    # 2. 快照票绑定 query：第一页取票后换 query 翻页必须拒绝。
    p1 = client.get("/api/workbench/v1/outsourcing/receipts?size=1&query=Heat").get_json()
    snap = p1["meta"]["snapshot_ref"]
    p2_ok = client.get(f"/api/workbench/v1/outsourcing/receipts?size=1&page=2&query=Heat&snapshot_ref={snap}")
    assert p2_ok.status_code == 200
    p2_bad = client.get(f"/api/workbench/v1/outsourcing/receipts?size=1&page=2&query=XO2&snapshot_ref={snap}")
    assert p2_bad.status_code == 409

    # 3. 非法 query 拒绝（超 200 字或含空字节）。
    assert client.get("/api/workbench/v1/outsourcing/receipts?query=" + "a" * 201).status_code == 400

    # 4. 合法回厂结案后，已封存的 origin_json 单谓词检索直接命中且不二次 EXISTS 查活成员表。
    case.returned(single_ref)
    res_returned = client.get("/api/workbench/v1/outsourcing/receipts?status=returned&query=XO3")
    assert res_returned.status_code == 200
    returned_items = res_returned.get_json()["data"]["items"]
    assert [row["outsourcing_ref"] for row in returned_items] == [single_ref]
    assert returned_items[0]["confirmedState"] == "returned"
    search_sqls = []
    with case.shipments.reader.read_snapshot():
        conn.set_trace_callback(search_sqls.append)
        try:
            traced_page = case.shipments.reader.receipts(
                status="returned", query="XO3", as_of=NOW, bind_snapshot=lambda _content: None
            )
        finally:
            conn.set_trace_callback(None)
    assert [row["outsourcing_ref"] for row in traced_page["items"]] == [single_ref]
    receipt_queries = [sql for sql in search_sqls if "FROM WorkbenchOutsourcingReceipts" in sql]
    assert receipt_queries
    assert all("WorkbenchOutsourcingMembers" not in sql and "BatchOperations" not in sql for sql in receipt_queries), receipt_queries

    # 5. 导航准入：允许成对 batch_ref + operation_ref（与 outsourcing_ref 互斥）。
    b_ref, o_ref = "a" * 48, "b" * 48
    _restore("outsourcing", {"batch_ref": b_ref, "operation_ref": o_ref, "return_to": {"view": "dashboard"}})
    for bad in (
        {"batch_ref": b_ref},
        {"operation_ref": o_ref},
        {"outsourcing_ref": single_ref, "batch_ref": b_ref, "operation_ref": o_ref},
    ):
        try:
            _restore("outsourcing", bad)
        except WorkbenchNavigationInvalid:
            pass
        else:
            raise AssertionError(f"Expected WorkbenchNavigationInvalid for {bad}")


def test_outsourcing_frontend_quick_assist_buttons_and_initial_create_jump():
    """外协新增弹窗支持显式填当前时间、基于发出时间按自然日推算预计回厂（+1/+3/+7 天与单工序 ext_days）、
    填待回剩余数与禁用态对称禁用；从值班台带 batchRef+operationRef 进入时自动打开新增并预选目标工序。"""
    from tests._support.gantt_current_js import run_current_js

    assert run_current_js(r"""
const OutsourcingContract = h.module('OutsourcingContract.js');
const { addCalendarDays } = OutsourcingContract;
const { OutsourcingWorkspace } = h.module('OutsourcingWorkspace.jsx');
const WorkbenchGuards = h.module('WorkbenchGuards.js').default;

assert.strictEqual(OutsourcingContract.commandApi, undefined, 'Redundant commandApi wrapper removed from OutsourcingContract');
assert.strictEqual(addCalendarDays('2026-10-31T08:30:00', 1), '2026-11-01T08:30:00');
assert.strictEqual(addCalendarDays('2026-02-28T08:30:00', 1), '2026-03-01T08:30:00');
assert.strictEqual(addCalendarDays('2026-10-10T08:30:00', 2.5), '2026-10-12T20:30:00');

const batchRef = h.reference(701), opRef = h.reference(702), supplierRef = h.reference(703), partRef = h.reference(704);
const targetRow = {
  operation_ref: opRef, business_code: 'XO-702', sequence: 20, piece: null, label: '热处理',
  batch_ref: batchRef, supplier_ref: supplierRef, outsourcing_ref: null, can_register: true, issues: [],
  ext_days: 5, target_quantity: 12,
  batch: { ref: batchRef, business_code: 'B-701', label: '齿轮轴' },
  supplier: { ref: supplierRef, business_code: 'S-1', label: '华东热处理' },
  part: { ref: partRef, business_code: 'P-701', label: '齿轮轴' },
};
const receiptQueries = [], targetQueries = [];
let pendingReceiptResolve = null;
h.serve({
  'GET /api/workbench/v1/outsourcing/receipts': call => {
    receiptQueries.push(call.query);
    if (call.query.query === '慢查询') {
      return new Promise(resolve => {
        pendingReceiptResolve = () => resolve(h.route.envelope({ items: [], page: { number: 1, size: 10, total: 0, pages: 1 }, as_of: '2026-10-10T08:00:00', tracking_basis: 'manual_receipt_facts' }));
      });
    }
    return h.route.envelope({ items: [], page: { number: 1, size: 10, total: 0, pages: 1 }, as_of: '2026-10-10T08:00:00', tracking_basis: 'manual_receipt_facts' });
  },
  'GET /api/workbench/v1/outsourcing/targets': call => {
    targetQueries.push(call.query);
    return h.route.envelope({
      items: [targetRow],
      checked_operations: [{ operation_ref: opRef, status: 'eligible', item: targetRow, outsourcing_ref: null }],
      page: { number: 1, size: 10, total: 1, pages: 1 },
      grouping_basis: 'explicit_receipt_membership', dates_inferred: false,
    });
  },
});

const click = node => node.props.onClick({ currentTarget: {}, preventDefault() {} });
const btn = (tree, label) => h.walk(tree).find(n => n.type === 'button' && h.text(n) === label);
const inputByLabel = (tree, label) => h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === label);

// 1. 从值班台带 batchRef+operationRef 跳入并预选后，零修改点刷新与点取消均不触发脏守卫误报。
const prompts = [];
const unsub = WorkbenchGuards.subscribe(p => { if (p) { prompts.push(p); WorkbenchGuards.resolvePrompt(p.id, false); } });
try {
  const m0 = h.mount(OutsourcingWorkspace, { batchRef, operationRef: opRef, returnTo: { view: 'dashboard' } });
  let tree0 = await m0.settle();
  assert(h.text(tree0).includes('已选 1 道') && h.text(tree0).includes('XO-702'), '自动预选来源未登记外协工序');
  // 后台刷新可登记工序只换行证据，不标脏。
  const refreshTargetsBtn = h.walk(tree0).find(n => n.type === 'button' && n.props['aria-label'] === '刷新可登记工序');
  click(refreshTargetsBtn);
  tree0 = await m0.settle();
  click(btn(tree0, '取消'));
  tree0 = await m0.settle();
  assert.strictEqual(prompts.length, 0, 'Pre-selected initial target with zero user edits must not trigger dirty guard on cancel');
  assert(!btn(tree0, '预检核对'), 'Pristine pre-selected modal closes cleanly without confirmation prompt');
  m0.unmount();

  // 重新打开并由用户真实取消勾选预选工序后，点取消必须触发脏守卫。
  const m1 = h.mount(OutsourcingWorkspace, { batchRef, operationRef: opRef, returnTo: { view: 'dashboard' } });
  let tree1 = await m1.settle();
  const removeBtn = h.walk(tree1).find(n => n.type === 'button' && n.props['aria-label'] === '移除工序 XO-702');
  click(removeBtn);
  tree1 = await m1.settle();
  click(btn(tree1, '取消'));
  tree1 = await m1.settle();
  assert.strictEqual(prompts.length, 1, 'User unchecking pre-selected operation marks dialog dirty');
  m1.unmount();
} finally {
  unsub();
}

const m = h.mount(OutsourcingWorkspace, { batchRef, operationRef: opRef, returnTo: { view: 'dashboard' } });
let tree = await m.settle();
assert.strictEqual(targetQueries[0].batch_ref, batchRef, '跳转带 batch_ref 限定来源批次');
assert.strictEqual(targetQueries[0].check_operation_refs, opRef, '跳转带 check_operation_refs 核对目标工序');
assert(h.text(tree).includes('已选 1 道') && h.text(tree).includes('XO-702'), '自动预选来源未登记外协工序');

// 初始发出时间留空，+1天 与按工艺周期按钮禁用；不自动预填时间。
assert.strictEqual(inputByLabel(tree, '实际发出').props.value, '');
assert.strictEqual(btn(tree, '+1天').props.disabled, true);
assert.strictEqual(btn(tree, '按工艺 +5天').props.disabled, true);

// 填入发出时间后，+1天 / +3天 / +7天 与 按工艺 +5天 可用。
inputByLabel(tree, '实际发出').props.onChange({ target: { value: '2026-10-10T09:00:00' } });
tree = await m.settle();
assert.strictEqual(btn(tree, '+1天').props.disabled, false);
assert.strictEqual(btn(tree, '按工艺 +5天').props.disabled, false);
click(btn(tree, '按工艺 +5天'));
tree = await m.settle();
assert.strictEqual(inputByLabel(tree, '计划回厂').props.value, '2026-10-15T09:00:00');
click(btn(tree, '+3天'));
tree = await m.settle();
assert.strictEqual(inputByLabel(tree, '计划回厂').props.value, '2026-10-13T09:00:00');

// 填待回剩余数填入 12 件。
click(btn(tree, '填待回剩余数（12 件）'));
tree = await m.settle();
assert.strictEqual(inputByLabel(tree, '本次到货数量').props.value, '12');

// 点击填当前时间写入合法秒级时间戳。
const fillNowBtns = h.walk(tree).filter(n => n.type === 'button' && h.text(n) === '填当前时间');
assert(fillNowBtns.length >= 2);
click(fillNowBtns[1]);
tree = await m.settle();
assert(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/.test(inputByLabel(tree, '到货时间').props.value));

// 主列表查找框：支持中文 IME 合成完毕再发请求，且加载中绝不 disabled 打断连续打字。
const beforeIme = receiptQueries.length;
const searchInput = () => inputByLabel(tree, '查找外协登记');
searchInput().props.onCompositionStart();
searchInput().props.onChange({ target: { value: 'rechuli' } });
tree = await m.settle();
assert.strictEqual(receiptQueries.length, beforeIme, 'IME composition intermediate input must not dispatch query');
assert.strictEqual(searchInput().props.value, 'rechuli');
searchInput().props.onCompositionEnd({ target: { value: '热处理' } });
tree = await m.settle();
assert.strictEqual(receiptQueries.at(-1).query, '热处理');

// 加载中搜索框保持可输入（disabled 不为 true），继续键入立即发起新查询。
searchInput().props.onChange({ target: { value: '慢查询' } });
m.update();
tree = m.tree;
assert(!searchInput().props.disabled, 'Search input must stay enabled while receipts request is loading');
searchInput().props.onChange({ target: { value: '慢查询2' } });
if (pendingReceiptResolve) pendingReceiptResolve();
tree = await m.settle();
assert.strictEqual(receiptQueries.at(-1).query, '慢查询2');

click(btn(tree, '清除筛选'));
tree = await m.settle();
assert.strictEqual(receiptQueries.at(-1).query, undefined);
assert.strictEqual(searchInput().props.value, '');

m.unmount();
return true;
""")["result"] is True


def test_targets_consume_frozen_batch_external_contexts_and_invalidate_on_context_change(
    external_handling_case, monkeypatch
):
    """D8.1: 外协可选目标直接消费冻结的 BatchExternalContexts（含合并段周期与同组 ref），
    且 BatchExternalContexts 变更必须使目标列表快照失效；同合并段不同供应商不给伪周期。"""
    from tests._support.gantt_current_js import run_current_js
    from tests.workbench.outsourcing_support import api as outsourcing_api

    case, conn = external_handling_case, external_handling_case.conn
    rows = conn.execute(
        "SELECT o.id, o.batch_id, o.op_code, o.seq, o.supplier_id, b.part_no, r.ref AS operation_ref "
        "FROM BatchOperations o "
        "JOIN Batches b ON b.batch_id = o.batch_id "
        "JOIN WorkbenchPlanSourceRefs r ON r.active = 1 AND r.source_key = CAST(o.id AS TEXT) "
        "WHERE o.op_code IN ('XO1', 'XO2', 'XO3') ORDER BY o.op_code"
    ).fetchall()
    by_code = {row["op_code"]: dict(row) for row in rows}
    xo1, xo2, xo3 = by_code["XO1"], by_code["XO2"], by_code["XO3"]

    # 故意把 XO1/XO2 的 BatchOperations.ext_days 改脏为 99，验证合并段读取以冻结 BatchExternalContexts.total_days 为准；
    # XO3 为 separate 单道外协，读取自身 ext_days=4 且 external_group_ref 为 None。
    conn.execute("UPDATE BatchOperations SET ext_days = 99 WHERE op_code IN ('XO1', 'XO2')")
    conn.execute("UPDATE BatchOperations SET ext_days = 4 WHERE op_code = 'XO3'")
    conn.execute("DELETE FROM BatchExternalContexts WHERE operation_id IN (?, ?, ?)", (xo1["id"], xo2["id"], xo3["id"]))
    grp_ref = "d" * 48
    conn.executemany(
        "INSERT INTO BatchExternalContexts "
        "(operation_id, part_no, sequence, origin, captured_at, template_operation_id, template_operation_ref, template_status, "
        "group_id, group_ref, merge_mode, total_days, start_sequence, end_sequence, supplier_id) "
        "VALUES (?, ?, ?, 'template_copy', '2026-09-09T08:00:00', ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)",
        [
            (xo1["id"], xo1["part_no"], xo1["seq"], 11, "a" * 48, "G1", grp_ref, "merged", 7, xo1["seq"], xo2["seq"], xo1["supplier_id"]),
            (xo2["id"], xo2["part_no"], xo2["seq"], 12, "b" * 48, "G1", grp_ref, "merged", 7, xo1["seq"], xo2["seq"], xo2["supplier_id"]),
            (xo3["id"], xo3["part_no"], xo3["seq"], 13, "c" * 48, None, None, "separate", None, None, None, xo3["supplier_id"]),
        ],
    )
    conn.commit()

    client = outsourcing_api(case.shipments, monkeypatch)
    res1 = client.get("/api/workbench/v1/outsourcing/targets?size=20")
    assert res1.status_code == 200
    body1 = res1.get_json()
    snap1 = body1["meta"]["snapshot_ref"]
    items1 = {item["business_code"]: item for item in body1["data"]["items"]}
    assert items1["XO1"]["ext_days"] == 7
    assert items1["XO1"]["external_group_ref"] == grp_ref
    assert items1["XO2"]["ext_days"] == 7
    assert items1["XO2"]["external_group_ref"] == grp_ref
    assert items1["XO3"]["ext_days"] == 4
    assert items1["XO3"]["external_group_ref"] is None

    # 修改 BatchExternalContexts 后，旧目标列表 snapshot_ref 必须失效（409）。
    conn.execute("UPDATE BatchExternalContexts SET total_days = 9 WHERE operation_id IN (?, ?)", (xo1["id"], xo2["id"]))
    conn.commit()
    stale = client.get(f"/api/workbench/v1/outsourcing/targets?size=20&snapshot_ref={snap1}")
    assert stale.status_code == 409

    res2 = client.get("/api/workbench/v1/outsourcing/targets?size=20")
    assert res2.status_code == 200
    items2 = {item["business_code"]: item for item in res2.get_json()["data"]["items"]}
    assert items2["XO1"]["ext_days"] == 9 and items2["XO2"]["ext_days"] == 9

    # A15: 按精确 (batch_id, group_ref, piece_id) 三元组补齐合并段成员（含整批 piece_id IS NULL 与合法独立分件批次多组覆盖），
    # 绝不因共享 template group_ref 跨批、跨分件或跨组笛卡尔过读。
    grp2_ref = "e" * 48
    conn.execute("INSERT INTO Batches(batch_id, part_no, part_name, quantity) VALUES ('B-OTHER', ?, 'Part', 2)", (xo1["part_no"],))
    conn.execute("INSERT INTO Batches(batch_id, part_no, part_name, quantity) VALUES ('B-PIECES', ?, 'Part', 2)", (xo1["part_no"],))
    conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, supplier_id, ext_days) "
        "VALUES ('XO-OTHER-B', 'B-OTHER', NULL, ?, 'T1', 'External', 'external', ?, 5)",
        (xo1["seq"], xo1["supplier_id"]),
    )
    other_b_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code='XO-OTHER-B'").fetchone()[0]
    piece_specs = [
        ("XO-P1-G1A", "P1", xo1["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-P1-G1B", "P1", xo2["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-P1-G2A", "P1", xo2["seq"] + 1, "G2", grp2_ref, xo2["seq"] + 1, xo2["seq"] + 2),
        ("XO-P2-G1A", "P2", xo1["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-P2-G1B", "P2", xo2["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-01-G1A", "01", xo1["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-01-G1B", "01", xo2["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
        ("XO-1-G1A", "1", xo1["seq"], "G1", grp_ref, xo1["seq"], xo2["seq"]),
    ]
    piece_ids = {}
    ctx_rows = [
        (other_b_id, xo1["part_no"], xo1["seq"], 11, "a" * 48, "G1", grp_ref, xo1["seq"], xo2["seq"], xo1["supplier_id"]),
    ]
    for code, piece_id, seq_no, gid, gref, sseq, eseq in piece_specs:
        conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, piece_id, seq, op_type_id, op_type_name, source, supplier_id, ext_days) "
            "VALUES (?, 'B-PIECES', ?, ?, 'T1', 'External', 'external', ?, 3)",
            (code, piece_id, seq_no, xo1["supplier_id"]),
        )
        op_id = conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (code,)).fetchone()[0]
        piece_ids[code] = op_id
        ctx_rows.append((op_id, xo1["part_no"], seq_no, 11, "a" * 48, gid, gref, sseq, eseq, xo1["supplier_id"]))
    conn.executemany(
        "INSERT INTO BatchExternalContexts "
        "(operation_id, part_no, sequence, origin, captured_at, template_operation_id, template_operation_ref, template_status, "
        "group_id, group_ref, merge_mode, total_days, start_sequence, end_sequence, supplier_id) "
        "VALUES (?, ?, ?, 'template_copy', '2026-09-09T08:00:00', ?, ?, 'active', ?, ?, 'merged', 9, ?, ?, ?)",
        ctx_rows,
    )
    conn.commit()
    source_repo = case.shipments.reader.sources.repo
    whole_contexts, whole_members = source_repo.external_contexts_for_operations(
        [{"operation_id": xo1["id"], "batch_id": xo1["batch_id"], "piece_id": None}]
    )
    assert sorted(row["id"] for row in whole_members) == sorted([xo1["id"], xo2["id"]])
    for ctx in whole_contexts.values():
        assert not ({"group_id", "start_sequence", "end_sequence"} & set(ctx))
    _, p1_g1_members = source_repo.external_contexts_for_operations(
        [{"operation_id": piece_ids["XO-P1-G1A"], "batch_id": "B-PIECES", "piece_id": "P1"}]
    )
    assert sorted(row["id"] for row in p1_g1_members) == sorted([piece_ids["XO-P1-G1A"], piece_ids["XO-P1-G1B"]])
    multi_contexts, multi_piece_members = source_repo.external_contexts_for_operations(
        [
            {"operation_id": piece_ids["XO-P1-G1A"], "batch_id": "B-PIECES", "piece_id": "P1"},
            {"operation_id": piece_ids["XO-P2-G1A"], "batch_id": "B-PIECES", "piece_id": "P2"},
        ]
    )
    assert sorted(row["id"] for row in multi_piece_members) == sorted([
        piece_ids["XO-P1-G1A"], piece_ids["XO-P1-G1B"], piece_ids["XO-P2-G1A"], piece_ids["XO-P2-G1B"],
    ])
    for ctx in multi_contexts.values():
        assert not ({"group_id", "start_sequence", "end_sequence"} & set(ctx))
    # 跨整批 + 分件多组混合查询：精确按 (batch_id, group_ref, piece_id) 过滤，不交叉带出其他组或跨批成员。
    _, mixed_members = source_repo.external_contexts_for_operations(
        [
            {"operation_id": xo1["id"], "batch_id": xo1["batch_id"], "piece_id": None},
            {"operation_id": piece_ids["XO-P1-G2A"], "batch_id": "B-PIECES", "piece_id": "P1"},
        ]
    )
    assert sorted(row["id"] for row in mixed_members) == sorted([
        xo1["id"], xo2["id"], piece_ids["XO-P1-G2A"],
    ])
    # 前导零分件 '01' 与 '1' 在 SQL 三元组匹配中严格按 TEXT 保真隔离，不串线。
    _, leading_zero_members = source_repo.external_contexts_for_operations(
        [{"operation_id": piece_ids["XO-01-G1A"], "batch_id": "B-PIECES", "piece_id": "01"}]
    )
    assert sorted(row["id"] for row in leading_zero_members) == sorted([
        piece_ids["XO-01-G1A"], piece_ids["XO-01-G1B"],
    ])
    # SQLite 3.35.5 计划由去重 batch_id 驱动 idx_batch_operations_batch 单次扫批，绝不退化为外层 targets × BatchOperations 重复扫描。
    from data.repositories.workbench_outsourcing_source_repo import _MERGED_MEMBER_CONTEXTS_SQL

    plan_details = [
        row["detail"]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + _MERGED_MEMBER_CONTEXTS_SQL,
            (json.dumps([["B-PIECES", grp_ref, "P1"], ["B-PIECES", grp_ref, "P2"], ["B-PIECES", grp_ref, "01"]]),),
        ).fetchall()
    ]
    plan_text = "\n".join(plan_details)
    assert "USE TEMP B-TREE FOR DISTINCT" in plan_text, plan_text
    assert "SEARCH TABLE BatchOperations AS o USING INDEX idx_batch_operations_batch (batch_id=?)" in plan_text, plan_text
    assert "SEARCH TABLE BatchExternalContexts AS c USING INTEGER PRIMARY KEY" in plan_text, plan_text
    assert any("LIST SUBQUERY" in line for line in plan_details), plan_text
    scan_b_idx = next(i for i, line in enumerate(plan_details) if "AS b" in line)
    op_search_idx = next(i for i, line in enumerate(plan_details) if "BatchOperations AS o" in line)
    assert scan_b_idx < op_search_idx, plan_text

    # 前端 OutsourcingContract.processExtDays + OutsourcingControls 候选搜索 IME 合成保护 + 0.125 天精确显示
    assert run_current_js("""
const C = h.module('OutsourcingContract.js').default;
const Controls = h.module('OutsourcingControls.jsx').default;
const a = { batch_ref: 'b1', supplier_ref: 's1', piece: null, ext_days: 7, external_group_ref: 'grp-1' };
const b = { batch_ref: 'b1', supplier_ref: 's1', piece: null, ext_days: 7, external_group_ref: 'grp-1' };
const c = { batch_ref: 'b1', supplier_ref: 's1', piece: null, ext_days: 7, external_group_ref: 'grp-2' };
const single = { batch_ref: 'b1', supplier_ref: 's1', piece: null, ext_days: 0.125, external_group_ref: null };
assert.strictEqual(C.processExtDays('single', [single]), 0.125);
assert.strictEqual(C.processExtDays('single', [a, b]), null);
assert.strictEqual(C.processExtDays('merged', [a, b]), 7);
assert.strictEqual(C.processExtDays('merged', [a]), null);
assert.strictEqual(C.processExtDays('merged', [a, c]), null);
assert.strictEqual(C.processExtDays('merged', [a, single]), null);

// 1) 候选工序搜索框 IME 合成保护：合成中只更新草稿不发请求，合成结束发一次且同值不重发
const targetQueries = [];
const opRef = h.reference(901), batchRef = h.reference(902), supRef = h.reference(903), partRef = h.reference(904);
const targetRow = {
  operation_ref: opRef, business_code: 'XO-IME', sequence: 10, piece: null, label: '电镀',
  batch_ref: batchRef, supplier_ref: supRef, outsourcing_ref: null, ext_days: 0.125, external_group_ref: null,
  target_quantity: 5, can_register: true, issues: [],
  batch: { ref: batchRef, business_code: 'B-IME', label: '轴' },
  supplier: { ref: supRef, business_code: 'S-IME', label: '电镀厂' },
  part: { ref: partRef, business_code: 'P-IME', label: '轴' },
};
h.serve({
  'GET /api/workbench/v1/outsourcing/targets': call => {
    targetQueries.push(call.query.query || '');
    return h.route.envelope({ items: [targetRow], page: { number: 1, size: 10, total: 1, pages: 1 } });
  },
});
const cmd = h.commandStub({ phase: 'idle', busy: false, unconfirmed: false, error: null });
const m = h.mount(Controls.Editor, {
  item: null, initialTarget: null, command: cmd, memory: { open: () => '张三', notice: '' },
  settlement: { loading: false, done: false, error: null, retry() {} }, onClose() {}, onOpen() {},
});
let tree = await m.settle();
assert.strictEqual(targetQueries.length, 1);
const searchInput = () => h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '查找外协工序');
searchInput().props.onCompositionStart();
searchInput().props.onChange({ target: { value: 'diandu' } });
tree = await m.settle();
assert.strictEqual(targetQueries.length, 1, 'IME 合成期间不得发出候选工序搜索请求');
assert.strictEqual(searchInput().props.value, 'diandu');
searchInput().props.onCompositionEnd({ target: { value: '电镀' } });
tree = await m.settle();
assert.strictEqual(targetQueries.length, 2, 'IME 合成结束提交一次候选搜索');
assert.strictEqual(targetQueries[1], '电镀');
// 紧随其后的同值 onChange 不重发
searchInput().props.onChange({ target: { value: '电镀' } });
tree = await m.settle();
assert.strictEqual(targetQueries.length, 2, '同值不重发候选搜索');

// 2) 选中 ext_days=0.125 的工序后，「按工艺 +0.125天」精确显示（不四舍五入成 +0.13天）
const radio = h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '选择工序 XO-IME');
radio.props.onChange({ target: { checked: true } });
tree = await m.settle();
const processBtn = h.walk(tree).find(n => n.type === 'button' && h.text(n).startsWith('按工艺 +'));
assert.strictEqual(h.text(processBtn), '按工艺 +0.125天');
m.unmount();
return true;
""")["result"] is True
