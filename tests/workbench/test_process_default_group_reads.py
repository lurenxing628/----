"""Default merged outsourcing segments: one rule for route forms, route files and source confirmations."""

import sqlite3
import uuid

from flask import g, request

from core.infrastructure.transaction import TransactionManager
from core.services.workbench.process import group_defaults, route_facts
from core.services.workbench.process.file_codec import encode_process_file
from core.services.workbench.process.files import WorkbenchProcessFileService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
from tests.workbench.process_commands_support import (
    SETTLED_NOW,
    identity_for,
    op_ref,
    ref_for,
    route_input,
    run_stage,
    source_input,
    stage_database,
)
from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_route_support import review_route
from tests.workbench.process_stage_api_support import success

_stage_fixture = stage_database
_file_api_fixture = file_api_fixture
_OUTSOURCING_TABLES = {"Suppliers", "WorkbenchSupplierProfiles", "WorkbenchSupplierOpTypes", "WorkbenchOpTypePolicies"}
_ROUTE_ENTRIES = ("/route-preview", "/route_confirm", "/process-files/route/preview", "/process-files/route/confirm")


def _merge_by_default(conn):
    conn.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('PROC-EX','merged')")
    conn.commit()


def _default_groups(conn, part_no="PROC-001"):
    """Each group the defaults created, with the sequences of its member operations."""
    groups = conn.execute("""SELECT group_id,start_seq,end_seq,merge_mode,total_days,supplier_id FROM ExternalGroups
        WHERE part_no=? AND group_id LIKE 'WB-%' ORDER BY start_seq""", (part_no,)).fetchall()
    return [(row["start_seq"], row["end_seq"], row["merge_mode"], row["total_days"], row["supplier_id"],
             [seq for (seq,) in conn.execute("SELECT seq FROM PartOperations WHERE ext_group_id=? AND status='active' "
                                             "ORDER BY seq", (row["group_id"],))])
            for row in groups]


def _import_routes(conn, rows):
    service = WorkbenchProcessFileService(conn)
    content = encode_process_file("route", rows, "csv").content
    preview, _ = service.preview_import("route", content, file_format="csv", mode="upsert", target_ref=None)
    assert all(not row["errors"] for row in preview.as_dict()["rows"]), preview.as_dict()["rows"]
    return service, preview


def _only_s2_capable(conn):
    conn.execute("DELETE FROM WorkbenchSupplierOpTypes WHERE supplier_id='PROC-S' AND op_type_id='PROC-EX'")
    conn.commit()


def test_route_confirm_groups_consecutive_new_outsourcing_by_its_supplier(stage_conn):
    # 唯一可用承接供应商 PROC-S2 时自动带出并把连续 >=2 道外协合成默认段；单道外协（70）不自动建组。
    _merge_by_default(stage_conn)
    _only_s2_capable(stage_conn)
    run_stage(stage_conn, "route_confirm", route_input(stage_conn, "10车削20热处理30检验40热处理50热处理60检验70热处理"))
    # 20 保留原组 PROC-G；60 隔开 40-50 与 70，单道 70 不自动建合并段。
    assert _default_groups(stage_conn) == [(40, 50, "merged", 4.5, "PROC-S2", [40, 50])]
    assert [seq for (seq,) in stage_conn.execute(
        "SELECT seq FROM PartOperations WHERE ext_group_id='PROC-G' AND status='active'")] == [20]
    row70 = stage_conn.execute(
        "SELECT supplier_id, ext_days, ext_group_id FROM PartOperations WHERE part_no='PROC-001' AND seq=70"
    ).fetchone()
    assert tuple(row70) == ("PROC-S2", 4.5, None)


def test_a_route_review_projects_each_retained_group_once(stage_conn, monkeypatch):
    route = "10车削20热处理30检验40热处理50热处理60检验70热处理"
    _merge_by_default(stage_conn)
    _only_s2_capable(stage_conn)
    run_stage(stage_conn, "route_confirm", route_input(stage_conn, route))
    projected, original = [], route_facts.project_group

    def project(group, members):
        projected.append(group["group_id"])
        return original(group, members)

    monkeypatch.setattr(route_facts, "project_group", project)
    identity = identity_for(stage_conn)
    with WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref).read_snapshot() as scope:
        preview = review_route(stage_conn, scope, identity, {"mode": "text", "route_raw": route})
    # 20 属 PROC-G，40/50 共享默认段，70 不建组按逐序周期显示：两段各只投影一次。
    assert sorted(projected) == sorted(set(projected)) and len(projected) == 2
    days = {row["sequence"]: row["external_days"] for row in preview["operations"]}
    assert (days[20], days[40], days[50], days[70]) == (6.75, 4.5, 4.5, 4.5)


def test_source_confirm_groups_an_operation_it_newly_outsources(stage_conn):
    # 单道新外协（仅 30）不自动建合并段；连续 2 道及以上（30、40）新外协才自动建段。
    _merge_by_default(stage_conn)
    run_stage(stage_conn, "route_confirm", route_input(stage_conn, "10车削20热处理30检验40检验"), key="route-add-seq-4001")
    payload = source_input(stage_conn)
    for row in payload["operations"]:
        if row["ref"] == op_ref(stage_conn, 30):
            row.update(source="external", op_type_ref=ref_for(stage_conn, "op_type", "PROC-EX"),
                       supplier_ref=ref_for(stage_conn, "supplier", "PROC-S2"))
    run_stage(stage_conn, "source_confirm", payload, key="source-single-outsourcing")
    assert _default_groups(stage_conn) == []

    # 把 30 改回自制，再把 30、40 一起新改为同一供应商外协，形成 30..40 合并段。
    back = source_input(stage_conn)
    for row in back["operations"]:
        if row["ref"] == op_ref(stage_conn, 30):
            row.update(source="internal", op_type_ref=ref_for(stage_conn, "op_type", "PROC-IN"), supplier_ref=None)
    run_stage(stage_conn, "source_confirm", back, key="source-revert-30")
    pair = source_input(stage_conn)
    for row in pair["operations"]:
        if row["ref"] in (op_ref(stage_conn, 30), op_ref(stage_conn, 40)):
            row.update(source="external", op_type_ref=ref_for(stage_conn, "op_type", "PROC-EX"),
                       supplier_ref=ref_for(stage_conn, "supplier", "PROC-S2"))
    run_stage(stage_conn, "source_confirm", pair, key="source-pair-outsourcing")
    assert _default_groups(stage_conn) == [(30, 40, "merged", 4.5, "PROC-S2", [30, 40])]


def test_route_file_shares_one_current_default_catalog(stage_conn, monkeypatch, record_property):
    _merge_by_default(stage_conn)
    _only_s2_capable(stage_conn)
    service, preview = _import_routes(stage_conn, [{"business_code": code, "label": "新增零件", "route_raw": "10热处理20热处理"}
                                                   for code in ("DEFAULT-01", "DEFAULT-02")])
    reads, original = [], group_defaults.default_catalog

    def catalog(*args):
        reads.append(True)
        return original(*args)

    monkeypatch.setattr(group_defaults, "default_catalog", catalog)
    with TransactionManager(stage_conn).transaction(begin_immediate=True):
        outcome = service.confirm_import(preview, discard_group_refs=[], now=SETTLED_NOW)
    assert outcome.result == "committed" and len(reads) == 1
    for code in ("DEFAULT-01", "DEFAULT-02"):
        assert _default_groups(stage_conn, code) == [(10, 20, "merged", 4.5, "PROC-S2", [10, 20])]
    record_property("default_supplier_catalog_builds", len(reads))


def _watch_route_entries(app, monkeypatch):
    """For each request of the four route entries, by request path: the tables its SELECTs read, as its connection's
    authorizer saw each one read while it was prepared, and how many times its one snapshot read the outsourcing
    catalogs. A write's foreign-key check of a supplier column is part of that write, not a SELECT."""
    seen = []
    original = WorkbenchProcessQueryRepository.outsourcing_catalog

    @app.before_request
    def watch():
        entry = {"path": request.path, "tables": set(), "outsourcing_reads": 0}
        seen.append(entry)
        prepared = set()

        def authorize(action, table, *_):
            if action == sqlite3.SQLITE_READ:
                prepared.add(table)
            return sqlite3.SQLITE_OK

        def executed(sql):
            # A statement starts running right after it is prepared, so the reads seen since the last one are its own.
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                entry["tables"].update(prepared)
            prepared.clear()

        g.db.set_authorizer(authorize)
        g.db.set_trace_callback(executed)

    def counted(repo):
        seen[-1]["outsourcing_reads"] += 1
        return original(repo)

    monkeypatch.setattr(WorkbenchProcessQueryRepository, "outsourcing_catalog", counted)
    return lambda: {entry: [row for row in seen if row["path"].endswith(entry)] for entry in _ROUTE_ENTRIES}


def _confirm_form_route(api, code, route_raw):
    """The form's route preview and confirmation of ``route_raw`` on part ``code``; returns the preview."""
    route = {"mode": "text", "route_raw": route_raw}
    preview = success(api.post("route-preview", route, code))
    assert preview["data"]["can_confirm_route"], preview
    success(api.post("route_confirm", {"request_key": "route-" + uuid.uuid4().hex,
                                       "write_token": preview["data"]["write_context"]["write_token"],
                                       "input": {"route": route, "discard_group_refs": []}}, code))
    return preview["data"]


def _confirm_file_routes(api, rows):
    """The route file's preview and confirmation of ``rows``; returns the preview rows by part code."""
    preview = api.preview_rows("route", rows)
    assert preview["data"]["can_confirm"], preview
    success(api.file_post("route", "confirm", api.file_body(preview)))
    return {row["business_code"]: row for row in preview["data"]["rows"]}


def _active_seqs(api, code):
    return [row["seq"] for row in api.rows("PartOperations", "part_no=? AND status='active'", (code,))]


def test_internal_routes_read_no_outsourcing_catalog_at_any_route_entry(file_api, monkeypatch):
    entries = _watch_route_entries(file_api.client.application, monkeypatch)
    # PROC-002 has no template; PROC-004 only a deleted internal operation, which the file restores.
    _confirm_form_route(file_api, "PROC-002", "10车削20检验")
    _confirm_file_routes(file_api, [{"business_code": "PROC-002", "route_raw": "10车削20检验30车削"},
                                    {"business_code": "PROC-004", "route_raw": "10车削20检验"},
                                    {"business_code": "INTERNAL-01", "label": "自制件", "route_raw": "10车削20检验"}])
    for path, requests in entries().items():
        assert len(requests) == 1, path
        assert requests[0]["tables"] & _OUTSOURCING_TABLES == set(), path
        assert "OpTypes" in requests[0]["tables"] and requests[0]["outsourcing_reads"] == 0, path
    assert _active_seqs(file_api, "PROC-002") == [10, 20, 30]
    assert _active_seqs(file_api, "PROC-004") == _active_seqs(file_api, "INTERNAL-01") == [10, 20]


def test_outsourced_routes_read_the_outsourcing_catalogs_once_and_show_their_default_segments(file_api, monkeypatch):
    file_api.execute("INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('PROC-EX','merged')")
    entries = _watch_route_entries(file_api.client.application, monkeypatch)
    preview = _confirm_form_route(file_api, "PROC-002", "10车削20热处理30热处理40检验50热处理")
    rows = _confirm_file_routes(file_api, [{"business_code": "OUT-01", "label": "外协件", "route_raw": "10热处理20热处理"}])
    for path, requests in entries().items():
        assert len(requests) == 1 and requests[0]["outsourcing_reads"] == 1, path
        assert _OUTSOURCING_TABLES <= requests[0]["tables"], path
    segment = "保存后将归入外协段 {} 至 {}，按统一周期 3.25 天计算一次。"
    form = {row["sequence"]: row for row in preview["operations"]}
    assert [form[seq]["supplier_label"] for seq in (20, 30, 50)] == ["热处理厂"] * 3
    assert all(form[seq]["basis"].endswith(segment.format(20, 30)) for seq in (20, 30))
    # A segment of one operation and the internal work say nothing about merging.
    assert not any("外协段" in form[seq]["basis"] for seq in (10, 40, 50))
    assert all(row["operation"]["basis"].endswith(segment.format(10, 20))
               for row in rows["OUT-01"]["route_summary"]["differences"])
    with file_api.database() as conn:
        assert _default_groups(conn, "PROC-002") == [(20, 30, "merged", 3.25, "PROC-S", [20, 30])]
        assert _default_groups(conn, "OUT-01") == [(10, 20, "merged", 3.25, "PROC-S", [10, 20])]
