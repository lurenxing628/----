"""Snapshot source capture preserves exact instance rules and evaluates registered members once."""

from collections import Counter

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.dashboard.external import load_external
from core.services.workbench.dashboard.external_handling import DashboardExternalHandling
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
        changed = conn.total_changes
        result, receipts = load_external(conn, NOW)
        stored, _ = read_stored(WorkbenchDashboardRepository(conn))
        DashboardExternalHandling(conn).read(result, receipts, stored)
        assert conn.total_changes == changed
        assert validate_calls[tuple(registered["operation_refs"])] == 1
        assert scoped_calls[tuple(registered["operation_refs"])] == 1
        assert len(validate_calls) == 1 and len(scoped_calls) == 1
        assert result["unregistered_count"] == 1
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
            "FROM WorkbenchOutsourcingReceipts WHERE returned IS NULL "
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
        conn.set_trace_callback(post_capture_sql.append)
        try:
            return orig_validate(self, target)
        finally:
            conn.set_trace_callback(None)

    def tracked_resolve(self, target):
        resolve_counts[tuple(target["operation_refs"])] += 1
        return orig_resolve(self, target)

    def tracked_scoped(self):
        scoped_targets.append(tuple(self.target["operation_refs"]))
        conn.set_trace_callback(post_capture_sql.append)
        try:
            return orig_scoped(self)
        finally:
            conn.set_trace_callback(None)

    monkeypatch.setattr(WorkbenchOutsourcingSourceService, "registered_target", tracked_validate)
    monkeypatch.setattr(WorkbenchOutsourcingSourceService, "_resolve_raw", tracked_resolve)
    monkeypatch.setattr(RegisteredTarget, "scoped_source", tracked_scoped)

    dashboard_queries = []
    with case.shipments.reader.read_snapshot():
        conn.set_trace_callback(dashboard_queries.append)
        try:
            summary, receipts = load_external(conn, NOW)
            stored, _ = read_stored(WorkbenchDashboardRepository(conn))
            observations, _ = DashboardExternalHandling(conn).read(summary, receipts, stored)
        finally:
            conn.set_trace_callback(None)

    assert not any("WorkbenchOutsourcingFacts" in sql for sql in dashboard_queries)
    assert not any("identity_json" in sql for sql in dashboard_queries)
    assert not any("FROM WorkbenchOutsourcingMembers WHERE operation_ref IN" in sql for sql in dashboard_queries)
    unreg_sql = [sql for sql in dashboard_queries if "m.outsourcing_ref IS NULL" in sql]
    assert len(unreg_sql) == 1
    assert "Batches" not in unreg_sql[0] and "Parts" not in unreg_sql[0]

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
        "reason": "Checked return receipt",
        "returned": "2026-09-09T15:00:00",
        "confirmedState": "returned",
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
    assert cmd_svc.preview(update_payload, now=NOW)["write_context"]["memberships"] is None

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

