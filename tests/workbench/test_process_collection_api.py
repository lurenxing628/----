"""Cross-page deletion binds the actual list snapshot and explicit refs."""

import pytest

from tests.workbench.process_collection_api_support import (
    COLLECTION,
    LIST,
    TABLE,
    collection_api_fixture,
    conditions,
    enforce_readonly,
    rejected,
    seed_table_rows,
    success,
)
from tests.workbench.process_commands_support import SETTLED_NOW

_fixture = collection_api_fixture
_DUPLICATE_QUERY = "查询条件里有重复的项，请重新选择。"
_FACET_UNREADABLE = "筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"
_LIST_UNREADABLE = "排序或筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"


@pytest.mark.parametrize("raw,message", [
    ('{"refs": [], "refs": [], "scope": {}, "snapshot_ref": "x"}', "删除预检没有执行：提交的内容有重复项。请刷新页面后重新提交。"),
    *[('{"refs": [], "scope": {}, "snapshot_ref": "x", "page_size": ' + literal + "}",
       "删除预检没有执行：提交的内容格式不正确。请刷新页面后重新提交。") for literal in ("NaN", "Infinity", "-Infinity", "1e999")],
    ('{"refs": [], "scope": {}', "删除预检没有执行：提交的内容格式不正确。请刷新页面后重新提交。"),
])
def test_process_body_rejects_duplicate_keys_and_nonfinite_numbers_with_route_texts(collection_api, raw, message):
    response = collection_api.client.post(COLLECTION + "bulk-preview", data=raw, content_type="application/json")
    assert rejected(response, "invalid_input", 400)["error"]["message"] == message


@pytest.mark.parametrize("request_options,code,status,message", [
    ({"query_string": {"x": "1"}, "data": "{}", "content_type": "application/json"}, "invalid_input", 400,
     "删除预检没有执行：提交的内容格式不正确，也不能在网址上附加条件。请刷新页面后重新提交。"),
    ({"data": "{}", "content_type": "text/plain"}, "invalid_input", 400,
     "删除预检没有执行：提交的内容格式不正确，也不能在网址上附加条件。请刷新页面后重新提交。"),
    ({"data": "[]", "content_type": "application/json"}, "invalid_input", 400,
     "删除预检没有执行：提交的内容不完整。请刷新页面后重新提交。"),
    ({"data": " " * (4 * 1024 * 1024 + 1), "content_type": "application/json"}, "capacity_exceeded", 413,
     "删除预检没有执行：一次提交的内容太多，系统没有截断处理。请缩小范围后重新提交。"),
])
def test_process_body_transport_size_and_shape_keep_route_texts(collection_api, request_options, code, status, message):
    response = collection_api.client.post(COLLECTION + "bulk-preview", **request_options)
    assert rejected(response, code, status)["error"]["message"] == message


@pytest.mark.parametrize("path,query,message", [
    (TABLE + "facets/label", {"scope": '{"query": "a", "query": "b"}'}, _DUPLICATE_QUERY),
    (TABLE + "facets/label", {"scope": '{"query": "a", "page": NaN}'}, _FACET_UNREADABLE),
    (TABLE + "facet-selection/label", {"scope": '{"stage": "ready", "size": 1e999}'}, _FACET_UNREADABLE),
    (TABLE + "facets/label", {"scope": '{"query": '}, _FACET_UNREADABLE),
    (LIST, {"column_filters": '{"label": {"mode": "include", "mode": "exclude", "values": []}}'}, _DUPLICATE_QUERY),
    (LIST, {"column_filters": '{"label": {"mode": "include", "values": [Infinity]}}'}, _LIST_UNREADABLE),
    (LIST, {"sort": '[{"field": "label", "field": "stage", "direction": "asc"}]'}, _DUPLICATE_QUERY),
    (LIST, {"sort": '[{"field": "label", "direction": -Infinity}]'}, _LIST_UNREADABLE),
    (LIST, {"column_filters": "{"}, _LIST_UNREADABLE),
])
def test_process_query_json_rejects_duplicate_keys_and_nonfinite_numbers_with_route_texts(collection_api, path, query, message):
    response = collection_api.client.get(path, query_string=query)
    assert rejected(response, "invalid_input", 400)["error"]["message"] == message


def test_delete_cross_page_explicit_refs_survive_sorted_filtered_scope_and_match_js_contract(
    collection_api, monkeypatch, record_property
):
    from core.services.workbench.process.scope import ProcessFactScope
    from data.repositories.workbench_process_part_facts_repo import WorkbenchProcessPartFactsRepository

    api = collection_api
    codes = seed_table_rows(api, 43)
    original, calls = ProcessFactScope.page, []

    def page(scope, query):
        calls.append(query.number)
        return original(scope, query)

    with monkeypatch.context() as patch:
        patch.setattr(ProcessFactScope, "page", page)
        third = api.listing({"query": "TABLE-"}, size=20, page=3)
    assert calls == [3] and third["data"]["page"]["number"] == 3
    assert third["data"]["page"]["total"] == 43 and len(third["data"]["entities"]) == 3
    record_property("direct_page", 3)
    record_property("page_query_calls", len(calls))
    record_property("data_fields", sorted(third["data"]))
    token = third["meta"]["snapshot_ref"]
    repeated = api.listing({"query": "TABLE-"}, size=20, page=3, snapshot_ref=token)
    assert repeated["data"] == third["data"] and repeated["meta"].keys() == third["meta"].keys()
    assert repeated["meta"]["request_ref"] != third["meta"]["request_ref"]
    assert all(repeated["meta"][key] == value for key, value in third["meta"].items() if key != "request_ref")
    first = api.listing({"query": "TABLE-"}, size=20, snapshot_ref=token)
    refs = [third["data"]["entities"][-1]["ref"], first["data"]["entities"][0]["ref"], api.ref(code="PROC-003")]
    scope = {
        "query": "does not match selected refs",
        "stage": "ready",
        "sort": [{"field": "operation_count", "direction": "desc"}],
        "column_filters": conditions("label", []),
    }
    body = api.bound(refs, scope, size=1)
    before = api.snapshot()
    captured = []
    capture = WorkbenchProcessPartFactsRepository.capture

    def capture_selection(repo, selection):
        captured.append(tuple(selection))
        return capture(repo, selection)

    monkeypatch.setattr(WorkbenchProcessPartFactsRepository, "capture", capture_selection)
    with monkeypatch.context() as patch:
        seen = enforce_readonly(patch)
        raw = success(api.send("bulk-preview", body))
    assert seen and api.snapshot() == before
    preview = raw["data"]
    assert captured == [tuple(refs)]
    assert [row["entity_ref"] for row in preview["rows"]] == refs
    assert preview["summary"]["delete"] == 3 and preview["summary"]["rejected"] == 0
    assert all("expected" not in row and "input" not in row for row in preview["rows"])
    command = {"request_key": "api-cross-page-delete", "write_token": preview["write_context"]["write_token"],
               "input": {"preview_ref": preview["preview_ref"]}}
    captured.clear()
    result = success(api.send("bulk-confirm", command))
    assert captured == [tuple(refs)]
    assert [row["entity_ref"] for row in result["data"]["rows"]] == refs
    assert result["data"]["deleted_count"] == 3
    remaining = {row["part_no"] for row in api.rows("Parts")}
    assert not remaining.intersection({codes[0], codes[-1], "PROC-003"})
    assert set(codes[1:-1]) <= remaining
    for table in ("Batches", "BatchOperations", "Schedule", "Suppliers", "ExternalGroups"):
        assert api.snapshot()[1][table] == before[1][table]


@pytest.mark.parametrize("mutation,code,status", [
    ("UPDATE Parts SET part_name='renamed' WHERE part_no='PROC-002'", "stale_write", 409),
    ("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES ('REG-B','PROC-002','x',1,'2026-12-01')",
     "stale_write", 409),
])
def test_part_delete_confirm_rechecks_current_facts_atomically(collection_api, mutation, code, status):
    command = collection_api.delete_body()
    collection_api.execute(mutation)
    before = collection_api.snapshot()
    rejected(collection_api.send("bulk-confirm", command), code, status)
    assert collection_api.snapshot() == before


def test_part_delete_confirm_refuses_a_preview_with_rejected_rows(collection_api):
    collection_api.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) "
                           "VALUES ('REG-B','PROC-002','x',1,'2026-12-01')")
    command = collection_api.delete_body()
    before = collection_api.snapshot()
    rejected(collection_api.send("bulk-confirm", command), "constraint_conflict", 409)
    assert collection_api.snapshot() == before


def test_single_part_detail_prebinds_before_projection_and_tracks_shared_identity_revisions(collection_api, monkeypatch):
    from core.services.workbench.process.queries import WorkbenchProcessQueryService
    from core.services.workbench.process.scope import ProcessFactScope

    api = collection_api
    with api.database() as conn:
        conn.executemany(
            "INSERT INTO Suppliers(supplier_id,name,default_days,status) VALUES (?,?,3.0,'active')",
            [(f"BULK-SUP-{idx:04d}", f"Bulk Supplier {idx:04d}") for idx in range(1001)],
        )
        conn.commit()

    ref = api.ref(code="PROC-001")
    queries = []
    orig_init = WorkbenchProcessQueryService.__init__

    def traced_init(self, conn, *args, **kwargs):
        conn.set_trace_callback(queries.append)
        orig_init(self, conn, *args, **kwargs)

    monkeypatch.setattr(WorkbenchProcessQueryService, "__init__", traced_init)
    first_detail = success(api.client.get(f"/api/workbench/v1/entities/part/{ref}"))
    token = first_detail["meta"]["snapshot_ref"]
    assert len(first_detail["data"]["operations"]) == 3
    # 详情要给出每个工种可承接的供应商，整份工种与外协目录各只读一次。
    assert sum('SELECT * FROM "Suppliers" ORDER BY rowid' in sql for sql in queries) == 1
    assert sum('SELECT * FROM "OpTypes" ORDER BY rowid' in sql for sql in queries) == 1

    # Advance a shared dictionary table so the token becomes stale.
    with api.database() as conn:
        conn.execute("UPDATE Suppliers SET name='Updated Bulk Supplier' WHERE supplier_id='BULK-SUP-0000'")
        conn.commit()

    queries.clear()
    with monkeypatch.context() as patch:
        patch.setattr(
            ProcessFactScope,
            "resolved_detail",
            lambda *a, **kw: pytest.fail("Stale process_detail must reject before resolved_detail projection"),
        )
        stale_res = api.client.get(f"/api/workbench/v1/entities/part/{ref}", query_string={"snapshot_ref": token})
    assert rejected(stale_res, "snapshot_stale", 409)
    assert not any("FROM Suppliers" in sql or 'FROM "Suppliers"' in sql for sql in queries)
    assert not any('FROM "WorkbenchSupplierProfiles"' in sql for sql in queries)
    assert not any('FROM "WorkbenchSupplierOpTypes"' in sql for sql in queries)

    # Another part's read is stale for this ref; only an unbound read of a missing part is not found.
    foreign_res = api.client.get(f"/api/workbench/v1/entities/part/{'f' * 48}", query_string={"snapshot_ref": token})
    assert rejected(foreign_res, "snapshot_stale", 409)
    assert rejected(api.client.get(f"/api/workbench/v1/entities/part/{'f' * 48}"), "entity_not_found", 404)

    # An op type's or supplier's identity changes with its own row (a rename moves the identity's alternate key):
    # op_types / suppliers advance and the read is stale.
    for statement in ("UPDATE OpTypes SET name='车削改名' WHERE op_type_id='PROC-IN'",
                      "UPDATE Suppliers SET name='热处理厂改名' WHERE supplier_id='PROC-S'"):
        fresh_token = success(api.client.get(f"/api/workbench/v1/entities/part/{ref}"))["meta"]["snapshot_ref"]
        with api.database() as conn:
            conn.execute(statement)
            conn.commit()
        after_identity_change = api.client.get(
            f"/api/workbench/v1/entities/part/{ref}", query_string={"snapshot_ref": fresh_token}
        )
        assert rejected(after_identity_change, "snapshot_stale", 409)
    # A machine capability advances only machine_op_types and the op type identity's revision, neither of which the
    # process read uses: the read stays fresh.
    fresh_token = success(api.client.get(f"/api/workbench/v1/entities/part/{ref}"))["meta"]["snapshot_ref"]
    with api.database() as conn:
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('PROC-M','车床')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('PROC-M','PROC-IN')")
        conn.commit()
    success(api.client.get(f"/api/workbench/v1/entities/part/{ref}", query_string={"snapshot_ref": fresh_token}))


def test_raw_facts_skip_catalog_enrichment_and_part_list_uses_true_sql_pagination(collection_api, monkeypatch):
    from datetime import datetime

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_process_table_query import ProcessTablePageRequest
    from core.services.process.workflow_settlement import settle_part_workflows
    from core.services.workbench.process import template_facts
    from core.services.workbench.process.file_export import select_export_parts
    from core.services.workbench.process.queries import WorkbenchProcessQueryService
    from core.services.workbench.process.scope import ProcessFactScope
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    api = collection_api
    # Explicit export reads its parts' template rows without loading shared supplier/op_type catalogs.
    with api.database() as conn:
        reader = WorkbenchProcessQueryService(conn)
        with monkeypatch.context() as patch:
            for name in ("op_type_catalog", "outsourcing_catalog"):
                patch.setattr(
                    WorkbenchProcessQueryRepository,
                    name,
                    lambda *a, **kw: pytest.fail("Explicit export must read template rows without loading shared catalogs"),
                )
            with reader.read_snapshot() as scope:
                parts, _ = select_export_parts(scope, "explicit", [api.ref(code="PROC-001")], ProcessTablePageRequest())
                assert len(parts) == 1

        # Single-part resolved_detail constructs TemplateSourceFacts only once.
        source_calls = []
        orig_build = template_facts.TemplateSourceFacts

        def counted_build(*args, **kwargs):
            source_calls.append(True)
            return orig_build(*args, **kwargs)

        detail_ref = api.ref(code="PROC-001")
        with monkeypatch.context() as patch:
            patch.setattr(template_facts, "TemplateSourceFacts", counted_build)
            with WorkbenchProcessQueryService(conn, part_ref=detail_ref).read_snapshot() as scope:
                scope.resolve(detail_ref)
                scope.resolved_detail()
        assert len(source_calls) == 1

        # SQL true pagination: seed 65 parts with real stage gaps settled by settle_part_workflows,
        # and verify /entities/part uses LIMIT/OFFSET and json_each without loading full catalog tables.
        pg_codes = [f"PG-{idx:03d}" for idx in range(65)]
        conn.executemany(
            "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES (?,?,'10车削','yes')",
            [(code, f"分页件-{idx:03d}") for idx, code in enumerate(pg_codes)],
        )
        # PG-005 资料齐全（ready）；0..29 其余缺工时（hours）；30..49 缺归属（source）；50..64 无工序（route）。
        op_rows = []
        for idx, code in enumerate(pg_codes):
            if idx == 5:
                op_rows.append((code, "internal", 0.5, 0.25))
            elif idx < 30:
                op_rows.append((code, "internal", None, None))
            elif idx < 50:
                op_rows.append((code, None, None, None))
        conn.executemany(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_hours,unit_hours,status) "
            "VALUES (?,10,'PROC-IN','车削',?,?,?,'active')",
            op_rows,
        )
        conn.commit()
        with TransactionManager(conn).transaction(begin_immediate=True):
            settle_part_workflows(conn, pg_codes, now=datetime(2026, 9, 10, 12))

        page_queries = []
        req = ProcessTablePageRequest(
            query="PG-",
            number=2,
            size=10,
            sort=[{"field": "stage", "direction": "desc"}, {"field": "business_code", "direction": "asc"}],
        )
        with reader.read_snapshot() as scope:
            expected_page = scope.table(req).page(req)
        fresh_reader = WorkbenchProcessQueryService(conn)
        conn.set_trace_callback(page_queries.append)
        try:
            with fresh_reader.read_snapshot() as scope:
                actual_page = scope.page(req)
        finally:
            conn.set_trace_callback(None)
        assert {k: v for k, v in actual_page.items() if k != "create_context"} == expected_page
        assert len(actual_page["entities"]) == 10
        assert any("LIMIT 10 OFFSET 10" in sql for sql in page_queries)
        assert any("json_each" in sql for sql in page_queries)
        assert not any("ExternalGroups" in sql for sql in page_queries)
        assert not any("Suppliers" in sql for sql in page_queries)
        assert not any("OpTypes" in sql for sql in page_queries)

    # Pure text route-file preview/import (part_name / remark only, no route change) must not load supplier catalogs.
    with api.database() as conn:
        conn.executemany(
            "INSERT INTO Suppliers(supplier_id,name,default_days,status) VALUES (?,?,3.0,'active')",
            [(f"ROUTE-SUP-{idx:04d}", f"Route Supplier {idx:04d}") for idx in range(50)],
        )
        conn.commit()
        from core.services.workbench.process.files import WorkbenchProcessFileService

        service = WorkbenchProcessFileService(conn)
        csv_bytes = "图号,名称,备注\r\n'PROC-001,'更新后的零件名,'更新后的备注\r\n".encode("utf-8-sig")
        queries = []
        conn.set_trace_callback(queries.append)
        try:
            preview, extra = service.preview_import("route", csv_bytes, file_format="csv", mode="upsert", target_ref=None)
        finally:
            conn.set_trace_callback(None)
        preview_doc = preview.as_dict()
        assert preview_doc["rows"][0]["result"] == "update"
        assert set(preview_doc["rows"][0]["changes"]) == {"label", "remark"}
        assert extra["affected_groups"] == []
        assert not any('SELECT * FROM "Suppliers"' in sql for sql in queries)
        assert not any("WorkbenchSupplierProfiles" in sql for sql in queries)
        assert not any("WorkbenchSupplierOpTypes" in sql for sql in queries)
        assert not any('SELECT * FROM "OpTypes"' in sql for sql in queries)
        assert not any("WorkbenchOpTypePolicies" in sql for sql in queries)
        assert not any("kind IN ('op_type','supplier')" in sql for sql in queries)

    create_req = api.create_body()
    create_queries = []
    orig_reader_init = WorkbenchProcessQueryService.__init__

    def traced_reader_init(self, conn, *args, **kwargs):
        conn.set_trace_callback(create_queries.append)
        orig_reader_init(self, conn, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchProcessQueryService, "__init__", traced_reader_init)
        patch.setattr(
            ProcessFactScope,
            "raw_facts",
            lambda *a, **kw: pytest.fail("process_create must not call scope.raw_facts()"),
        )
        created_res = success(api.send("create", create_req))["data"]
        assert created_res["business_code"] == "API-NEW"
        assert any("SELECT 1 FROM Parts WHERE part_no =" in sql for sql in create_queries)
        assert not any('SELECT * FROM "PartOperations"' in sql for sql in create_queries)
        assert not any("ExternalGroups" in sql for sql in create_queries)

        dup_req = api.create_body({"business_code": "PROC-001", "label": "Dup", "route_raw": "", "remark": ""})
        create_queries.clear()
        rejected(api.send("create", dup_req), "constraint_conflict", 409)
        assert any("SELECT 1 FROM Parts WHERE part_no =" in sql for sql in create_queries)
        assert not any("PartOperations" in sql for sql in create_queries)
        assert not any("ExternalGroups" in sql for sql in create_queries)


def test_route_file_import_preserves_internal_spaced_part_without_touching_sibling_and_rejects_spaced_new_code(collection_api):
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.process.files import WorkbenchProcessFileService

    api = collection_api
    created = api.send(
        "create",
        api.create_body(
            {"business_code": "PROC 001", "label": "Spaced Part", "route_raw": None, "remark": "spaced-orig"}
        ),
    )
    assert success(created)["result"] == "committed"

    for padded_code in (" NEW-SPACED ", "\u00a0NEW-SPACED", "\u3000NEW-SPACED\u3000", "\x85NEW-SPACED"):
        bad_create = api.send(
            "create",
            api.create_body(
                {"business_code": padded_code, "label": "Bad Padded", "route_raw": None, "remark": None}
            ),
        )
        err = rejected(bad_create, "invalid_input", 422)["error"]
        assert "首尾空格" in err["message"]

    with api.database() as conn:
        service = WorkbenchProcessFileService(conn)

        bad_csv = (
            "图号,名称,备注\r\n"
            "'PROC 001,'Spaced Renamed,'spaced-updated\r\n"
            "' NEW-SPACED ,'New Spaced,'\r\n"
            "'\u3000WIDE-SPACED\u3000,'Wide Spaced,'\r\n"
        ).encode("utf-8-sig")
        bad_preview, _ = service.preview_import("route", bad_csv, file_format="csv", mode="upsert", target_ref=None)
        bad_doc = bad_preview.as_dict()
        assert bad_doc["summary"]["rejected"] == 2
        assert bad_doc["rows"][0]["business_code"] == "PROC 001"
        assert bad_doc["rows"][0]["action"] == "update"
        assert bad_doc["rows"][0]["errors"] == []
        for idx, expected_code, row_no in ((1, " NEW-SPACED ", 3), (2, "\u3000WIDE-SPACED\u3000", 4)):
            assert bad_doc["rows"][idx]["business_code"] == expected_code
            assert bad_doc["rows"][idx]["errors"] == [
                {
                    "row": row_no,
                    "field": "business_code",
                    "code": "invalid_input",
                    "message": "图号不能有首尾空格，请重新输入。",
                }
            ]

        # 顺带验证 CSV 行尾多一个逗号产生的空列按 has_extra_columns 忽略，不误报多余列
        good_csv = "图号,名称,备注\r\n'PROC 001,'Spaced Renamed,,\r\n".encode("utf-8-sig")
        good_preview, _ = service.preview_import("route", good_csv, file_format="csv", mode="upsert", target_ref=None)
        good_doc = good_preview.as_dict()
        assert good_doc["summary"]["rejected"] == 0
        with TransactionManager(conn).transaction(begin_immediate=True):
            outcome = service.confirm_import(good_preview, discard_group_refs=[], now=SETTLED_NOW)
        assert outcome.result == "committed"
        spaced_row = conn.execute(
            "SELECT part_name, remark FROM Parts WHERE part_no='PROC 001'"
        ).fetchone()
        sibling_row = conn.execute(
            "SELECT part_name, remark FROM Parts WHERE part_no='PROC-001'"
        ).fetchone()
        assert (spaced_row["part_name"], spaced_row["remark"]) == ("Spaced Renamed", "spaced-orig")
        assert sibling_row["part_name"] != "Spaced Renamed"


def test_single_part_detail_handles_34000_soft_deleted_supplier_operations_without_sql_variable_limit(collection_api):
    from core.services.workbench.process.queries import WorkbenchProcessQueryService

    api = collection_api
    count = 34000
    with api.database() as conn:
        conn.executemany(
            "INSERT INTO Suppliers(supplier_id,name,default_days,status) VALUES (?,?,2.5,'active')",
            [(f"HIST-SUP-{idx:05d}", f"Hist Supplier {idx:05d}") for idx in range(count)]
            + [("UNRELATED-SUP", "Unrelated Supplier")],
        )
        conn.executemany(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'PROC-EX')",
            [(f"HIST-SUP-{idx:05d}",) for idx in range(count)] + [("UNRELATED-SUP",)],
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_days,status) "
            "VALUES ('PROC-001',?,'PROC-EX','热处理','external',?,2.5,'deleted')",
            [(100 + idx, f"HIST-SUP-{idx:05d}") for idx in range(count)],
        )
        conn.commit()

        ref = api.ref(code="PROC-001")
        reader = WorkbenchProcessQueryService(conn, part_ref=ref)
        with reader.read_snapshot() as scope:
            scope.resolve(ref)
            detail = scope.resolved_detail()

    assert detail["business_code"] == "PROC-001"
    assert len(detail["operations"]) == 3 + count
    active_ops = [op for op in detail["operations"] if op["status"] == "active"]
    deleted_ops = [op for op in detail["operations"] if op["status"] == "deleted"]
    assert len(active_ops) == 3
    assert len(deleted_ops) == count
    assert deleted_ops[-1]["supplier_label"] == f"Hist Supplier {count - 1:05d}"
    assert deleted_ops[-1]["issues"] == []

    http_detail = success(api.client.get(f"/api/workbench/v1/entities/part/{ref}"))["data"]
    assert len(http_detail["operations"]) == 3 + count


def test_old_detail_read_of_a_deleted_part_is_stale_and_only_unbound_reads_are_not_found(collection_api, monkeypatch):
    from core.services.workbench.process.queries import WorkbenchProcessQueryService
    from tests.workbench.process_stage_api_support import BASE

    api = collection_api
    ref, other = api.ref(code="PROC-003"), api.ref(code="PROC-001")
    detail, process = LIST + "/" + ref, BASE + "/process/" + ref + "/"
    token = success(api.client.get(detail))["meta"]["snapshot_ref"]
    foreign = success(api.client.get(LIST + "/" + other))["meta"]["snapshot_ref"]
    route = {"mode": "text", "route_raw": "10待归类"}

    def stage(snapshot_ref):
        return api.client.post(process + "stage-preview", json={
            "action": "source_confirm", "input": {"operations": [], "discard_group_refs": []}, "snapshot_ref": snapshot_ref})

    # 显式 null、别的零件的读票，在打开读事务之前就按过期拒绝。
    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchProcessQueryService, "read_snapshot", lambda *a, **kw: pytest.fail("坏读票要在读库之前拒绝"))
        rejected(api.client.post(process + "route-preview", json={**route, "snapshot_ref": None}), "snapshot_stale")
        rejected(api.client.post(process + "route-preview", json={**route, "snapshot_ref": foreign}), "snapshot_stale")
        rejected(api.client.get(detail, query_string={"snapshot_ref": foreign}), "snapshot_stale")
        rejected(stage(foreign), "snapshot_stale")

    success(api.send("bulk-confirm", api.delete_body([ref])))
    assert api.rows("Parts", "part_no='PROC-003'") == []
    # 零件删掉后，原详情的读票处处按过期拒绝；只有不带读票的读取才报零件不存在。
    rejected(api.client.get(detail, query_string={"snapshot_ref": token}), "snapshot_stale")
    rejected(api.client.post(process + "route-preview", json={**route, "snapshot_ref": token}), "snapshot_stale")
    rejected(stage(token), "snapshot_stale")
    rejected(api.client.get(detail), "entity_not_found", 404)
    rejected(api.client.post(process + "route-preview", json=route), "entity_not_found", 404)


def test_hours_confirm_ignores_deleted_operation_supplier_and_process_scope_drops_dead_detail(
    collection_api, monkeypatch
):
    """R4-OD-11a + R4-OD-12b：移除最后一道外协工序后确认剩余自制工时不再因历史 deleted 工序全读供应商目录；
    ProcessFactScope.detail 死转发已移除。"""
    from core.services.workbench.process.scope import ProcessFactScope
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
    from tests.workbench.process_stage_api_support import StageAPI

    assert "detail" not in ProcessFactScope.__dict__

    stage_api = StageAPI(collection_api.client)
    # PROC-001 初始含 20/21 外协工序（SUP-A）；将路线改为纯自制 10车削（保留历史 deleted 外协工序及其 supplier_id）。
    preview = success(stage_api.preview("route_confirm", {"route": {"mode": "text", "route_raw": "10车削"}}, code="PROC-001"))
    discard_refs = [row["ref"] for row in preview["data"]["affected_groups"]]
    route_res = stage_api.confirm(
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10车削"}, "discard_group_refs": discard_refs},
        code="PROC-001",
    )
    assert route_res["data"]["stage"] == "route", route_res
    src_payload = stage_api.source(code="PROC-001")
    src_res = stage_api.confirm("source_confirm", src_payload, code="PROC-001")
    assert src_res["data"]["stage"] == "source", src_res

    hours_payload = stage_api.hours(code="PROC-001")
    hours_body = stage_api.body("hours_confirm", hours_payload, "PROC-001")
    with monkeypatch.context() as mp:
        mp.setattr(
            WorkbenchProcessQueryRepository,
            "outsourcing_catalog",
            lambda *_a, **_kw: pytest.fail("仅剩自制有效工序时确认工时不应读取 outsourcing_catalog"),
        )
        hours_res = success(stage_api.post("hours_confirm", hours_body, "PROC-001"))
    assert hours_res["data"]["stage"] == "hours", hours_res

    # R5-MIN-4 ③ + R5-OD-8b + R5-OD-8c + R7-OD-14：超页 409 零签读票与写票；列筛选下推工具栏搜索；批删单条强关联 JOIN Parts 查询。
    from core.services.workbench.facts.table_cells import text_cell
    from web.public_token_registry import _EXTENSION_KEY

    ext = collection_api.client.application.extensions[_EXTENSION_KEY]
    before_reads = set(ext.get("workbench-read-v1", {}).get("tokens", ()))
    before_writes = set(ext.get("workbench-write-v1", {}).get("tokens", ()))
    over_resp = collection_api.client.get("/api/workbench/v1/entities/part", query_string={"page": 99, "size": 20})
    assert over_resp.status_code == 409
    assert set(ext.get("workbench-read-v1", {}).get("tokens", ())) == before_reads
    assert set(ext.get("workbench-write-v1", {}).get("tokens", ())) == before_writes

    seeded_codes = seed_table_rows(collection_api, 40)
    target_code = seeded_codes[20]
    summary_counts = []
    orig_summaries = WorkbenchProcessQueryRepository.part_table_summaries
    with monkeypatch.context() as mp_sum:
        mp_sum.setattr(
            WorkbenchProcessQueryRepository,
            "part_table_summaries",
            lambda repo, q: (
                lambda rows: (summary_counts.append(len(rows)), rows)[1]
            )(orig_summaries(repo, q)),
        )
        filtered_resp = collection_api.listing(
            {
                "query": target_code,
                "column_filters": {"business_code": {"mode": "include", "values": [text_cell(target_code).key]}},
            }
        )
    assert filtered_resp["data"]["page"]["total"] == 1
    assert summary_counts == [1]

    del_sql = []
    with collection_api.database() as raw_conn:
        raw_conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('DEL-GONE','Gone'),('DEL-KEEP','Keep')")
        sup_ref = raw_conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind != 'part' AND active = 1 LIMIT 1"
        ).fetchone()[0]
        raw_conn.commit()
    gone_ref = collection_api.ref(code="DEL-GONE")
    keep_ref = collection_api.ref(code="DEL-KEEP")
    with collection_api.database() as raw_conn:
        raw_conn.execute("DELETE FROM Parts WHERE part_no='DEL-GONE'")
        raw_conn.commit()
    orig_fetchall = WorkbenchProcessQueryRepository.fetchall
    from data.repositories.workbench_process_part_facts_repo import WorkbenchProcessPartFactsRepository

    with monkeypatch.context() as mp_del:
        mp_del.setattr(
            WorkbenchProcessPartFactsRepository,
            "fetchall",
            lambda repo, sql, params=(): (del_sql.append(sql), orig_fetchall(repo, sql, params))[1],
        )
        del_prev = collection_api.send(
            "bulk-preview",
            collection_api.bound([gone_ref, sup_ref, "f" * 48, keep_ref], {}),
        )
    del_body = success(del_prev)["data"]
    assert [row["result"] for row in del_body["rows"]] == ["rejected", "rejected", "rejected", "delete"]
    assert sum(
        "CROSS JOIN WorkbenchEntityRefs AS r ON r.ref = j.value AND r.kind = 'part' AND r.active = 1 "
        "JOIN Parts AS p ON p.part_no = r.entity_key" in s
        for s in del_sql
    ) == 1
    assert not any("LEFT JOIN Parts" in s for s in del_sql)
    assert not any("SELECT * FROM Parts WHERE" in s for s in del_sql)


def test_process_all_export_and_unfiltered_business_code_facets_skip_table_summaries_and_part_row_is_direct(
    collection_api, monkeypatch
):
    """R6-OD-16 + R6-OD-17：selection='all' 工艺导出不再调 scope.table 重复跑 Parts 汇总；无其他列筛选的图号分面走轻量 part_codes；
    单零件 ProcessFactScope.part_row 直接返回唯一零件事实行。"""
    from core.services.workbench.process.queries import WorkbenchProcessQueryService
    from core.services.workbench.process.scope import ProcessFactScope
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    part_ref = collection_api.ref(code="PROC-001")
    with collection_api.database() as raw_conn:
        reader = WorkbenchProcessQueryService(raw_conn, part_ref=part_ref)
        with reader.read_snapshot() as single_scope:
            assert single_scope.part_row()["part_no"] == "PROC-001"

    # 1) selection="all" 导出预检与下载均直接消费一次 scope.raw_facts()，不调用 ProcessFactScope.table（0 次 part_table_summaries）。
    list_snap = collection_api.listing({}, size=20)["meta"]["snapshot_ref"]
    with monkeypatch.context() as mp_exp:
        mp_exp.setattr(
            ProcessFactScope,
            "table",
            lambda *_a, **_kw: pytest.fail("selection='all' 工艺导出不应计算表格汇总"),
        )
        mp_exp.setattr(
            WorkbenchProcessQueryRepository,
            "part_table_summaries",
            lambda *_a, **_kw: pytest.fail("selection='all' 工艺导出不应执行 part_table_summaries"),
        )
        exp_prev = success(
            collection_api.client.post(
                "/api/workbench/v1/process-files/route/export-preview",
                json={"format": "csv", "selection": "all", "scope": {}, "page_size": 20, "snapshot_ref": list_snap},
            )
        )["data"]
        assert exp_prev["part_count"] >= 1
        dl_resp = collection_api.client.get(
            "/api/workbench/v1/process-files/route/export",
            query_string={"export_ref": exp_prev["export_ref"]},
        )
        assert dl_resp.status_code == 200

    # 2) 无其他列筛选时，business_code 的 facets 与 facet-selection 走轻量 part_codes，不触发 part_table_summaries。
    with monkeypatch.context() as mp_facet:
        mp_facet.setattr(
            WorkbenchProcessQueryRepository,
            "part_table_summaries",
            lambda *_a, **_kw: pytest.fail("无其他列筛选的图号分面不应聚合 Batches 与 PartOperations"),
        )
        facets_json = success(
            collection_api.client.get(
                TABLE + "facets/business_code",
                query_string={"scope": '{"query": "PROC-"}'},
            )
        )
        facets_body = facets_json["data"]
        assert any(opt["label"] == "PROC-001" for opt in facets_body["options"])
        sel_body = success(
            collection_api.client.get(
                TABLE + "facet-selection/business_code",
                query_string={"scope": '{"query": "PROC-"}', "snapshot_ref": facets_json["meta"]["snapshot_ref"]},
            )
        )["data"]
        assert sel_body["total"] == len(facets_body["options"])

    # 2b) selection="filtered" 导出（含搜索/阶段与列筛选）均走轻量身份筛选，不触发 part_table_summaries / batch_counts。
    from core.services.workbench.facts.table_cells import text_cell

    for exp_scope in (
        {"query": "PROC-", "sort": [{"field": "business_code", "direction": "desc"}]},
        {"column_filters": {"business_code": {"mode": "include", "values": [text_cell("PROC-001").key]}}},
    ):
        scoped_snap = collection_api.listing(exp_scope, size=20)["meta"]["snapshot_ref"]
        with monkeypatch.context() as mp_filt:
            mp_filt.setattr(
                ProcessFactScope,
                "table",
                lambda *_a, **_kw: pytest.fail("selection='filtered' 工艺导出不应计算全量表格投影"),
            )
            mp_filt.setattr(
                WorkbenchProcessQueryRepository,
                "part_table_summaries",
                lambda *_a, **_kw: pytest.fail("selection='filtered' 工艺导出不应执行 part_table_summaries"),
            )
            mp_filt.setattr(
                WorkbenchProcessQueryRepository,
                "batch_counts",
                lambda *_a, **_kw: pytest.fail("selection='filtered' 工艺导出不应查询 Batches"),
            )
            f_prev = success(
                collection_api.client.post(
                    "/api/workbench/v1/process-files/route/export-preview",
                    json={"format": "csv", "selection": "filtered", "scope": exp_scope, "page_size": 20, "snapshot_ref": scoped_snap},
                )
            )["data"]
            assert f_prev["part_count"] >= 1
            f_dl = collection_api.client.get(
                "/api/workbench/v1/process-files/route/export",
                query_string={"export_ref": f_prev["export_ref"]},
            )
            assert f_dl.status_code == 200

    # 3) R7-MIN-6：export-preview 在开读快照前完成跨范围票 409 与非法 selection/refs 400/422 校验（零业务 SQL）。
    detail_snap = success(collection_api.client.get(f"/api/workbench/v1/entities/part/{part_ref}"))["meta"]["snapshot_ref"]
    export_sql = []
    orig_q_init = WorkbenchProcessQueryService.__init__

    def traced_q_init(svc, conn, *args, **kwargs):
        conn.set_trace_callback(export_sql.append)
        orig_q_init(svc, conn, *args, **kwargs)

    with monkeypatch.context() as mp_pre_snap:
        mp_pre_snap.setattr(WorkbenchProcessQueryService, "__init__", traced_q_init)
        mp_pre_snap.setattr(
            WorkbenchProcessQueryService,
            "read_snapshot",
            lambda *_a, **_kw: pytest.fail("非法导出范围或跨范围旧票不应打开读快照"),
        )
        for kind_name in ("route", "hours"):
            # 跨范围票（即使同时提交非法 selection）优先返 409 snapshot_stale，零 SQL
            rejected(
                collection_api.client.post(
                    f"/api/workbench/v1/process-files/{kind_name}/export-preview",
                    json={
                        "format": "csv",
                        "selection": "bogus",
                        "scope": {"query": "OTHER"},
                        "page_size": 20,
                        "snapshot_ref": list_snap,
                    },
                ),
                "snapshot_stale",
                409,
            )
            rejected(
                collection_api.client.post(
                    f"/api/workbench/v1/process-files/{kind_name}/export-preview",
                    json={
                        "format": "csv",
                        "selection": "all",
                        "scope": {},
                        "page_size": 20,
                        "target_ref": part_ref,
                        "snapshot_ref": list_snap,
                    },
                ),
                "snapshot_stale",
                409,
            )
            # 同范围有效票但非法 selection / refs 直返 400 / 422，零 SQL
            for bad_body, expected_status in (
                ({"format": "csv", "selection": "bogus", "scope": {}, "page_size": 20, "snapshot_ref": list_snap}, 400),
                ({"format": "csv", "selection": "all", "scope": {}, "page_size": 20, "refs": [], "snapshot_ref": list_snap}, 400),
                ({"format": "csv", "selection": "explicit", "scope": {}, "page_size": 20, "snapshot_ref": list_snap}, 400),
                (
                    {
                        "format": "csv",
                        "selection": "all",
                        "scope": {},
                        "page_size": 20,
                        "target_ref": part_ref,
                        "snapshot_ref": detail_snap,
                    },
                    400,
                ),
                (
                    {
                        "format": "csv",
                        "selection": "explicit",
                        "scope": {},
                        "page_size": 20,
                        "refs": ["not-a-valid-ref"],
                        "snapshot_ref": list_snap,
                    },
                    422,
                ),
            ):
                rejected(
                    collection_api.client.post(
                        f"/api/workbench/v1/process-files/{kind_name}/export-preview",
                        json=bad_body,
                    ),
                    "invalid_input",
                    expected_status,
                )
    assert export_sql == []

    # 4) 详情给出各工种可承接的供应商（归属草稿据此提示），无工序、纯自制零件也一样：整份工种与外协目录各读一次。
    empty_ref = collection_api.ref(code="PROC-002")
    detail_sql = []
    with monkeypatch.context() as mp_empty_detail:
        mp_empty_detail.setattr(WorkbenchProcessQueryService, "__init__", traced_q_init)
        export_sql.clear()
        empty_detail = success(collection_api.client.get(f"/api/workbench/v1/entities/part/{empty_ref}"))["data"]
        detail_sql.extend(export_sql)
    assert empty_detail["operations"] == [] and empty_detail["external_groups"] == []
    assert empty_detail["supplier_candidates"] == {collection_api.ref("op_type", "PROC-EX"): [collection_api.ref("supplier", "PROC-S")]}
    for table in ("OpTypes", "Suppliers", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes"):
        assert sum('SELECT * FROM "' + table + '" ORDER BY rowid' in s for s in detail_sql) == 1

    inhouse_ref = collection_api.ref(code="PROC-004")
    inhouse_sql = []
    with monkeypatch.context() as mp_inhouse_detail:
        mp_inhouse_detail.setattr(WorkbenchProcessQueryService, "__init__", traced_q_init)
        export_sql.clear()
        inhouse_detail = success(collection_api.client.get(f"/api/workbench/v1/entities/part/{inhouse_ref}"))["data"]
        inhouse_sql.extend(export_sql)
    assert len(inhouse_detail["operations"]) == 1
    assert inhouse_detail["supplier_candidates"] == empty_detail["supplier_candidates"]
    for table in ("OpTypes", "Suppliers", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes"):
        assert sum('SELECT * FROM "' + table + '" ORDER BY rowid' in s for s in inhouse_sql) == 1

