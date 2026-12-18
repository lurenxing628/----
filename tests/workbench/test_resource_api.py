"""Real Flask resource creation, update, stale-context rejection, replay and deletion."""

import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from core.infrastructure.transaction import has_active_transaction_on_current_thread
from core.models.duration import DAY_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.facts.table_columns import sql_order
from core.services.workbench.resource import calendar_summary
from core.services.workbench.resource import scope as scope_module
from core.services.workbench.resource.metrics import _BASIS
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.shared.local_datetime import datetime_to_us
from core.shared.strict_json import canonical_json
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_resource_metrics_repo import WorkbenchResourceMetricsRepository
from data.repositories.workbench_resource_query_repo import WorkbenchResourceQueryRepository
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import (
    create_catalog,
    identity_for,
    resource_database,  # noqa: F401
    run_resource,
)

BASE = "/api/workbench/v1/entities/"


def _list(client, kind, **query):
    response = client.get(BASE + kind, query_string=query)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


def _detail(client, kind, ref):
    response = client.get(BASE + kind + "/" + ref)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def _create(client, kind, code, *, fields=None, relationships=None):
    token = _list(client, kind)["data"]["create_context"]["write_token"]
    payload = {"business_code": code, "label": "Name-" + code, "fields": fields or {}}
    if relationships is not None:
        payload["relationships"] = relationships
    body = {"request_key": "resource-create-" + kind + "-" + code, "write_token": token, "input": payload}
    response = client.post(BASE + kind + "/create", json=body)
    assert response.status_code == 200, response.get_data(as_text=True)
    ref = response.get_json()["data"]["entity_ref"]
    return ref, body


def _command(client, kind, ref, action, payload, *, context=None, key="resource-command-000001"):
    if context is None:
        context = _detail(client, kind, ref)["write_context"]
    return client.post(BASE + kind + "/" + ref + "/" + action,
                       json={"request_key": key, "write_token": context["write_token"], "input": payload})


#: 只给编号和名称新增的工种、设备、人员，其余列落库为表结构声明的默认值。
_CREATED_ROWS = {
    "op_type": ("SELECT name, category, remark FROM OpTypes WHERE op_type_id='ROW'",
                ("Name-ROW", "internal", None)),
    "machine": ("SELECT name, category, status, remark, team_id FROM Machines WHERE machine_id='ROW'",
                ("Name-ROW", None, "active", None, None)),
    "operator": ("SELECT name, status, remark, team_id FROM Operators WHERE operator_id='ROW'",
                 ("Name-ROW", "active", None, None)),
}


@pytest.mark.parametrize('kind', ['op_type', 'machine', 'operator', 'supplier', 'machine_group', 'shift_profile'])
def test_update_delete_and_replay_are_real_for_each_kind(app_client, db_path, kind):
    fields = {"default_days": 3} if kind == "supplier" else {}
    if kind == "supplier":
        _create(app_client, "supplier", "KEEP", fields={"default_days": 2})
    if kind == "shift_profile":
        fields = {"anchor_date": "2026-09-09", "cycle_days": 1,
                  "pattern": [{"day_offset": 0, "is_rest": False,
                               "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}]}]}
    ref, create = _create(app_client, kind, "ROW", fields=fields)
    if kind in _CREATED_ROWS:
        sql, expected = _CREATED_ROWS[kind]
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(sql).fetchone() == expected
    before = _detail(app_client, kind, ref)
    changed = _command(app_client, kind, ref, "update", {"label": "Changed"}, context=before["write_context"], key="resource-update-000001")
    assert changed.status_code == 200 and changed.get_json()["result"] == "committed"
    assert _detail(app_client, kind, ref)["label"] == "Changed"
    stale = _command(app_client, kind, ref, "update", {"label": "Stale"}, context=before["write_context"], key="resource-stale-000001")
    assert stale.status_code == 409 and stale.get_json()["committed"] is False
    replay = app_client.post(BASE + kind + "/create", json=create)
    assert replay.status_code == 200 and replay.get_json()["replayed"] is True
    deleted = _command(app_client, kind, ref, "delete", {}, key="resource-delete-000001")
    assert deleted.status_code == 200 and deleted.get_json()["result"] == "committed"
    assert app_client.get(BASE + kind + "/" + ref).status_code == 404
    malformed = app_client.get(BASE + kind + "/" + "z" * 48)
    assert malformed.status_code == 404 and malformed.get_json()["error"]["code"] == "entity_not_found"
    assert "已失效" in malformed.get_json()["error"]["message"]


def test_operator_calendar_month_offers_single_day_actions_and_range_preview_offers_range_action(app_client):
    # 范围设置与清除只认范围预检签发的令牌：月读不声称有这项能力。
    ref, _ = _create(app_client, "operator", "CAL-OP")
    month = app_client.get(BASE + "operator/" + ref + "/calendar/month", query_string={"year": 2026, "month": 10})
    assert month.status_code == 200, month.get_json()
    assert month.get_json()["data"]["write_context"]["capabilities"] == {
        "operator.calendar_delete": True, "operator.calendar_upsert": True}
    preview = app_client.post(BASE + "operator/" + ref + "/calendar/range-preview", json={"input": {
        "start_date": "2026-10-01", "end_date": "2026-10-07", "scope": "all", "operation": "delete"}})
    assert preview.status_code == 200, preview.get_json()
    context = preview.get_json()["data"]["write_context"]
    assert context["capabilities"] == {"operator.calendar_range": True} and context["write_token"]


def test_supplier_default_days_writes_admit_the_external_days_range(app_client):
    # 默认周期会派生成工序和外协组周期，新增、修改都按外协周期的同一值域 (0, 36500] 天准入。
    ref, _ = _create(app_client, "supplier", "S-MAX", fields={"default_days": 36500})
    assert _detail(app_client, "supplier", ref)["fields"]["default_days"] == 36500
    token = _list(app_client, "supplier")["data"]["create_context"]["write_token"]
    created = app_client.post(BASE + "supplier/create", json={
        "request_key": "resource-create-supplier-over-1", "write_token": token,
        "input": {"business_code": "S-OVER", "label": "over", "fields": {"default_days": 36500.5}}})
    updated = [_command(app_client, "supplier", ref, "update", {"fields": {"default_days": value}},
                        key="resource-update-supplier-bad-" + str(index))
               for index, value in enumerate((0, -1, 36500.5, True, "3"))]
    messages = ["默认周期必须大于 0 天且不超过 36500 天（100 年）。"] * 4 + ["默认周期必须填数字。"] * 2
    for response, message in zip([created] + updated, messages):
        assert response.status_code == 422, response.get_data(as_text=True)
        assert response.get_json()["error"]["message"] == message
    assert [row["business_code"] for row in _list(app_client, "supplier")["data"]["entities"]] == ["S-MAX"]
    assert _detail(app_client, "supplier", ref)["fields"]["default_days"] == 36500


def test_resource_summary_reads_calendar_facts_in_the_snapshot_and_computes_the_week_outside_it(app_client, monkeypatch):
    # 读快照只取日历原始事实；一周的策略日与归属工时在读快照退出后一次内核调用取回，期间不占任何 SQLite 事务。
    phases, runs = [], []
    read_inside = scope_module.read_resource_calendar
    week_inside = calendar_summary.global_days
    run_inside = ProjectFrame.run

    def read_calendar(conn, logger=None, *, as_of):
        phases.append(("read", has_active_transaction_on_current_thread()))
        return read_inside(conn, logger, as_of=as_of)

    def week(*args, **kwargs):
        phases.append(("compute", has_active_transaction_on_current_thread()))
        earlier = len(runs)
        result = week_inside(*args, **kwargs)
        phases.append(("kernel_calls", len(runs) - earlier))
        return result

    def run(frame):
        runs.append(has_active_transaction_on_current_thread())
        return run_inside(frame)

    monkeypatch.setattr(scope_module, "read_resource_calendar", read_calendar)
    monkeypatch.setattr(calendar_summary, "global_days", week)
    monkeypatch.setattr(ProjectFrame, "run", run)
    response = app_client.get("/api/workbench/v1/resources/summary")
    assert response.status_code == 200, response.get_json()
    calendar = response.get_json()["data"]["calendar"]
    assert len(calendar["days"]) == 7
    assert phases == [("read", True), ("compute", False), ("kernel_calls", 1)] and not any(runs)
    # 配置里存万分比，汇总对外仍是比值口径（前端乘 100 显示百分数）。
    assert (calendar["holiday_default_efficiency"]["status"], calendar["holiday_default_efficiency"]["value"]) == ("known", 0.8)


_SHIFT_DAY = {"start": "08:00", "end": "16:00", "day_offset": 0}
_NIGHT = {"start": "22:00", "end": "06:00", "day_offset": 0}


_DAY0 = "fields.pattern.0"


@pytest.mark.parametrize(("pattern", "message", "path"), [
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": None}], "工作时段必须按列表提交。", _DAY0 + ".periods", id="explicit-null"),
    pytest.param([{"day_offset": 0, "is_rest": False}], "工作时段必须按列表提交。", _DAY0 + ".periods", id="omitted-periods"),
    pytest.param([{"day_offset": 0, "is_rest": True, "periods": None}], "工作时段必须按列表提交。", _DAY0 + ".periods", id="rest-null"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": []}], "工作日请至少填写一个工作时段，或明确改为休息日。",
                 _DAY0 + ".periods", id="workday-empty"),
    pytest.param([{"day_offset": 0, "is_rest": True, "periods": [_SHIFT_DAY]}], "休息日不能填写工作时段。", _DAY0 + ".periods",
                 id="rest-with-periods"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY], "hours": 8}], "提交内容含有不支持的项", _DAY0,
                 id="legacy-hours"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY], "shiftStart": "08:00"}], "提交内容含有不支持的项", _DAY0,
                 id="legacy-shiftStart"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY], "shift_start": "08:00"}], "提交内容含有不支持的项", _DAY0,
                 id="legacy-shift_start"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY], "shift_end": "16:00"}], "提交内容含有不支持的项", _DAY0,
                 id="legacy-shift_end"),
    pytest.param([{"day_offset": 0, "is_rest": "no", "periods": [_SHIFT_DAY]}], "班次日期序号和休息标记不正确。", _DAY0, id="rest-flag"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_NIGHT]},
                  {"day_offset": 1, "is_rest": False, "periods": [{"start": "05:00", "end": "13:00", "day_offset": 0}]}],
                 "相邻轮换日期的班次时间重叠", _DAY0 + ".periods", id="adjacent-overlap"),
    pytest.param([{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY]},
                  {"day_offset": 1, "is_rest": False, "periods": [{"start": "22:00", "end": "09:00", "day_offset": 0}]}],
                 "相邻轮换日期的班次时间重叠", "fields.pattern.1.periods", id="cycle-wrap-overlap"),
    # 提交顺序与日序不同：重叠落在第 0 天，路径仍指回它的提交位置。
    pytest.param([{"day_offset": 1, "is_rest": False, "periods": [{"start": "05:00", "end": "13:00", "day_offset": 0}]},
                  {"day_offset": 0, "is_rest": False, "periods": [_NIGHT]}],
                 "相邻轮换日期的班次时间重叠", "fields.pattern.1.periods", id="unsorted-overlap"),
])
def test_shift_profile_write_entries_reject_invalid_pattern_days(app_client, pattern, message, path):
    fields = {"anchor_date": "2026-09-09", "cycle_days": len(pattern), "pattern": pattern}
    token = _list(app_client, "shift_profile")["data"]["create_context"]["write_token"]
    created = app_client.post(BASE + "shift_profile/create", json={
        "request_key": "resource-create-shift-invalid-1", "write_token": token,
        "input": {"business_code": "BAD", "label": "bad", "fields": fields}})
    assert created.status_code == 422, created.get_data(as_text=True)
    error = created.get_json()["error"]
    assert error["code"] == "invalid_input" and message in error["message"]
    assert error["fields"] == [{"path": path, "message": error["message"]}]
    assert _list(app_client, "shift_profile")["data"]["entities"] == []

    # 更新入口走同一条规则，且不留下任何改动。
    good = [{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY]}]
    ref, _ = _create(app_client, "shift_profile", "GOOD", fields={"anchor_date": "2026-09-09", "cycle_days": 1, "pattern": good})
    updated = _command(app_client, "shift_profile", ref, "update", {"fields": fields}, key="resource-update-shift-invalid-1")
    assert updated.status_code == 422 and message in updated.get_json()["error"]["message"]
    assert updated.get_json()["error"]["fields"] == [{"path": path, "message": updated.get_json()["error"]["message"]}]
    saved = _detail(app_client, "shift_profile", ref)["fields"]["pattern"]
    assert saved == [{"day_offset": 0, "is_rest": False, "periods": [_SHIFT_DAY]}]


def test_shift_profile_pattern_stores_only_periods_and_adjacent_rest_breaks_overlap(app_client):
    pattern = [{"day_offset": 0, "is_rest": False, "periods": [_NIGHT]},
               {"day_offset": 1, "is_rest": True, "periods": []},
               {"day_offset": 2, "is_rest": False, "periods": [{"start": "05:00", "end": "13:00", "day_offset": 0}]}]
    ref, _ = _create(app_client, "shift_profile", "ROT", fields={"anchor_date": "2026-09-09", "cycle_days": 3, "pattern": pattern})
    assert _detail(app_client, "shift_profile", ref)["fields"]["pattern"] == pattern

    # 相邻两日多段交错但半开区间无交集（第 0 日 22:00-23:00 + 次日 03:00-04:00，第 1 日 00:00-02:00）必须放行，不按首尾包络误拒
    interleaved = [
        {"day_offset": 0, "is_rest": False, "periods": [
            {"start": "22:00", "end": "23:00", "day_offset": 0},
            {"start": "03:00", "end": "04:00", "day_offset": 1},
        ]},
        {"day_offset": 1, "is_rest": False, "periods": [
            {"start": "00:00", "end": "02:00", "day_offset": 0},
        ]},
    ]
    ref2, _ = _create(app_client, "shift_profile", "ROT2", fields={"anchor_date": "2026-09-09", "cycle_days": 2, "pattern": interleaved})
    assert _detail(app_client, "shift_profile", ref2)["fields"]["pattern"] == interleaved


def test_plain_resource_pages_query_only_current_page_codes_and_lightweight_states(resource_conn, monkeypatch):
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "M2", "name": "second machine"})
    insert_row(conn, "MachineOpTypes", {"machine_id": "M2", "op_type_id": "OT1"})
    insert_row(conn, "Machines", {"machine_id": "M3", "name": "Ä"})
    insert_row(conn, "Operators", {"operator_id": "O2", "name": "second operator"})
    insert_row(conn, "Suppliers", {"supplier_id": "S2", "name": "second supplier", "default_ext_us": 2 * DAY_US})
    conn.executemany("INSERT INTO WorkbenchSupplierOpTypes(supplier_id, op_type_id) VALUES (?, 'EXT')", [("S1",), ("S2",)])
    conn.execute("UPDATE Machines SET name='车床AlPhA' WHERE machine_id IN ('M1','M2')")
    # 每类首页那一条（M3、O2）各有一条停机和个人日历，页面依赖计数不是 0。
    conn.execute("INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail) "
                 "VALUES ('M3','2026-09-09 09:00:00','2026-09-09 11:00:00',?,?,'maintenance','Maintenance')",
                 (datetime_to_us(datetime(2026, 9, 9, 9)), datetime_to_us(datetime(2026, 9, 9, 11))))
    conn.execute("INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,remark,periods_json) "
                 "VALUES ('O2','2026-09-09','holiday',10000,'no','no',NULL,'[]')")
    conn.commit()
    group, shift = create_catalog(conn, "machine_group"), create_catalog(conn, "shift_profile")
    op_type = identity_for(conn, "op_type")
    for code in ("M1", "M2"):
        run_resource(conn, "machine", "update", {"relationships": {"group_ref": group.ref}}, code=code)
    for code in ("O1", "O2"):
        run_resource(conn, "operator", "update", {"relationships": {
            "shift_profile_ref": shift.ref, "skill_refs": [op_type.ref],
        }}, code=code)

    assert not hasattr(WorkbenchResourceQueryRepository, "scope_state")
    counts, relations, member_reads = [], [], []
    assigned_counts = WorkbenchResourceTableRepository.assigned_counts
    page_relations = WorkbenchResourceTableRepository.page_relations
    member_counts = WorkbenchResourceTableRepository.member_counts

    def read_counts(repo, kind, codes, **options):
        counts.append((kind, tuple(codes)))
        return assigned_counts(repo, kind, codes, **options)

    def read_relations(repo, kind, codes):
        relations.append((kind, tuple(codes)))
        return page_relations(repo, kind, codes)

    def read_members(repo, kind, codes):
        member_reads.append((kind, tuple(codes)))
        return member_counts(repo, kind, codes)

    for kind in ("machine", "operator", "supplier", "op_type", "machine_group", "shift_profile"):
        reader = WorkbenchResourceQueryService(conn, kind)
        query = ResourcePageRequest(kind, size=1, direction="desc")
        counts.clear()
        relations.clear()
        member_reads.clear()
        with monkeypatch.context() as scoped:
            with reader.read_snapshot() as scope:
                assert not hasattr(scope, "_ensure_table_snapshot")
                assert not hasattr(scope, "create_snapshot")
                fingerprint = scope.state_fingerprint()
                rows = reader.repo.page_rows(query, sql_order(query))
                total = len(reader.repo.toolbar_keys(query))
                expected = [scope.detail(row["ref"]) for row in rows]
                scoped.setattr(WorkbenchResourceTableRepository, "assigned_counts", read_counts)
                scoped.setattr(WorkbenchResourceTableRepository, "page_relations", read_relations)
                scoped.setattr(WorkbenchResourceTableRepository, "member_counts", read_members)
                records, page = scope.page(query)
                codes = tuple(row["business_code"] for row in rows)
                assert len(codes) == 1
                assert records == expected
                if kind in ("machine", "operator"):
                    counted = "MachineDowntimes.machine_id" if kind == "machine" else "OperatorCalendar.operator_id"
                    assert records[0].state["dependencies"][counted] == 1
                assert page["total"] == total
                assert page["number"] == query.number and page["size"] == query.size
                assert page["sort"] == [{"field": query.sort, "direction": query.direction}]
                assert scope.state_fingerprint() == fingerprint
                assert not hasattr(scope, "table_identities")
                # 依赖计数只有 assigned_counts 一个入口，工种也走它。
                if kind in ("machine", "operator", "supplier", "op_type"):
                    assert counts == [(kind, codes)]
                else:
                    assert counts == []
                if kind in ("machine_group", "shift_profile"):
                    assert member_reads == [(kind, codes)]
                    assert "members" not in records[0].state
                    assert isinstance(records[0].state["member_count"], int)
                if kind == "supplier":
                    assert relations == []
                    assert "references" not in records[0].state["supplier"]
                    assert set(records[0].state["supplier"]["counts"]) == {
                        "part_operations", "batch_operations", "external_groups"
                    }
                if kind == "machine":
                    advanced, _ = scope.page(ResourcePageRequest(kind, query="车床alpha", sort="group_ref", direction="desc"))
                    assert [record.identity.entity_key for record in advanced] == ["M1", "M2"]
                    matched, _ = scope.page(ResourcePageRequest(kind, query="车床ALPHA", sort="label", direction="desc"))
                    assert matched == advanced
                    counts.clear()
                    unmatched, _ = scope.page(ResourcePageRequest(kind, query="ä"))
                    assert unmatched == [] and counts == []
                if kind == "supplier":
                    ascending, _ = scope.page(ResourcePageRequest(kind, sort="default_days"))
                    descending, _ = scope.page(ResourcePageRequest(kind, sort="default_days", direction="desc"))
                    assert [record.identity.entity_key for record in ascending] == ["S2", "S1"]
                    assert [record.identity.entity_key for record in descending] == ["S1", "S2"]


@pytest.mark.parametrize('kind,code,table,key', [
    ('op_type', 'OT1', 'OpTypes', 'op_type_id'), ('machine', 'M1', 'Machines', 'machine_id'),
    ('operator', 'O1', 'Operators', 'operator_id'), ('supplier', 'S1', 'Suppliers', 'supplier_id'),
])
def test_resource_import_captures_one_batch_and_applies_without_current_row_rereads(resource_conn, monkeypatch, kind, code, table, key):
    from collections import Counter

    from core.services.workbench.resource.files import WorkbenchResourceFileService
    from tests.workbench.resource_file_support import confirm, file_bytes

    conn = resource_conn
    other = code + '-SECOND'
    extra = {'default_ext_us': 2 * DAY_US} if kind == 'supplier' else {}
    insert_row(conn, table, {key: other, 'name': other, **extra})
    conn.commit()
    content = file_bytes([(code, 'prepared-first'), (other, 'prepared-second')], headers=('编号', '名称'))
    service = WorkbenchResourceFileService(conn, kind)
    category = 'internal' if kind == 'op_type' else None
    preview = service.preview_import(content, file_format='csv', mode='upsert', category=category)
    assert preview.as_dict()['summary']['rejected'] == 0, preview.as_dict()
    fact_reads, count_reads = [], []
    original_facts = WorkbenchResourceMetricsRepository.facts
    original_counts = WorkbenchResourceTableRepository.assigned_counts

    def captured(repo, names):
        fact_reads.extend(names)
        return original_facts(repo, names)

    def counts(repo, selected_kind, codes, **kwargs):
        count_reads.append((selected_kind, tuple(codes)))
        return original_counts(repo, selected_kind, codes, **kwargs)

    monkeypatch.setattr(WorkbenchResourceMetricsRepository, 'facts', captured)
    monkeypatch.setattr(WorkbenchResourceTableRepository, 'assigned_counts', counts)
    result = confirm(conn, kind, preview)
    assert result['result'] == 'committed'
    # 确认时整批已有资源的引用计数一次取完，不逐条重读。
    assert count_reads == [(kind, tuple(sorted([code, other])))]
    assert all(amount == 1 for amount in Counter(fact_reads).values())
    rows = {row[key]: row['name'] for row in conn.execute('SELECT * FROM ' + table)}
    assert (rows[code], rows[other]) == ('prepared-first', 'prepared-second')


def test_resource_import_ticket_binds_reference_counts_not_referencing_row_contents(resource_conn):
    """导入预检的写票只绑引用条数：引用这台设备的停机记录改了备注，旧预检照常写入；停机记录多了一条，旧预检作废。"""
    from core.services.workbench.resource.files import WorkbenchResourceFileService
    from tests.workbench.resource_file_support import confirm, file_bytes

    conn = resource_conn

    def add_downtime(day):
        start, end = datetime(2026, 10, day, 8), datetime(2026, 10, day, 10)
        return conn.execute(
            "INSERT INTO MachineDowntimes(machine_id, start_time, end_time, start_us, end_us, reason_code)"
            " VALUES ('M1', ?, ?, ?, ?, 'maintenance')",
            (start.isoformat(), end.isoformat(), datetime_to_us(start), datetime_to_us(end)),
        ).lastrowid

    downtime = add_downtime(1)
    conn.commit()
    service = WorkbenchResourceFileService(conn, 'machine')

    def preview(label):
        prepared = service.preview_import(file_bytes([('M1', label)], headers=('编号', '名称')),
                                          file_format='csv', mode='upsert', category=None)
        assert prepared.as_dict()['summary']['rejected'] == 0, prepared.as_dict()
        return prepared

    first = preview('renamed-once')
    count = first.as_dict()['rows'][0]['reference_count']
    conn.execute("UPDATE MachineDowntimes SET reason_detail = '更换刀具' WHERE id = ?", (downtime,))
    conn.commit()
    assert confirm(conn, 'machine', first)['result'] == 'committed'

    second = preview('renamed-twice')
    assert second.as_dict()['rows'][0]['reference_count'] == count
    add_downtime(2)
    conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as stale:
        confirm(conn, 'machine', second)
    assert stale.value.code == 'stale_write'
    assert conn.execute("SELECT name FROM Machines WHERE machine_id = 'M1'").fetchone()[0] == 'renamed-once'


@pytest.mark.parametrize('kind,special', [('operator', 'leave'), ('supplier', 'pending_review')])
def test_reasoned_status_changes_preserve_explicit_reason_then_become_unchanged(app_client, kind, special):
    fields = {'default_days': 2.5} if kind == 'supplier' else {}
    if kind == 'supplier':
        _create(app_client, 'supplier', 'KEEP', fields={'default_days': 2})
    ref, _body = _create(app_client, kind, 'REASONED', fields=fields)
    response = _command(app_client, kind, ref, 'update', {'fields': {'status': special}}, key='resource-reason-special-' + kind)
    assert response.status_code == 200, response.get_json()
    assert _detail(app_client, kind, ref)['status'] == special
    response = _command(app_client, kind, ref, 'update', {'fields': {'status': 'inactive'}}, key='resource-reason-inactive-' + kind)
    assert response.status_code == 200 and response.get_json()['result'] == 'committed'
    entity = _detail(app_client, kind, ref)
    assert entity['status'] == 'inactive'
    response = _command(app_client, kind, ref, 'update', {'fields': {'status': 'inactive'}}, key='resource-reason-unchanged-' + kind)
    assert response.status_code == 200 and response.get_json()['result'] == 'unchanged'


def test_resource_bulk_delete_prepares_one_current_set_and_keeps_rejected_selection_rows(resource_conn):
    from core.services.workbench.resource.bulk import WorkbenchResourceBulkService
    from tests.workbench.resource_file_support import confirm

    conn = resource_conn
    for code in ('DELETE-ONE', 'DELETE-TWO'):
        insert_row(conn, 'Machines', {'machine_id': code, 'name': code})
    conn.commit()
    service = WorkbenchResourceBulkService(conn, 'machine')
    with service.reader.read_snapshot():
        rejected = service.preview_delete(['f' * 48], scope=ResourcePageRequest(kind='machine')).as_dict()
    assert rejected['summary']['rejected'] == 1 and rejected['rows'][0]['entity_ref'] == 'f' * 48
    refs = [identity_for(conn, 'machine', code).ref for code in ('DELETE-ONE', 'DELETE-TWO')]
    with service.reader.read_snapshot():
        preview = service.preview_delete(refs, scope=ResourcePageRequest(kind='machine'))
    assert preview.as_dict()['summary']['rejected'] == 0

    result = confirm(conn, 'machine', preview)
    assert result['result'] == 'committed' and result['data']['deleted_count'] == 2
    assert conn.execute("SELECT COUNT(*) FROM Machines WHERE machine_id IN ('DELETE-ONE','DELETE-TWO')").fetchone()[0] == 0


def test_downtime_writes_reject_reversed_windows_and_check_overlap_only_when_the_window_changes(app_client, db_path):
    from datetime import datetime

    from core.shared.local_datetime import datetime_to_us

    ref, _ = _create(app_client, "machine", "M-DT")
    dt_base = BASE + "machine/" + ref + "/downtimes"

    def read_downtimes():
        res = app_client.get(dt_base)
        assert res.status_code == 200, res.get_json()
        return res.get_json()["data"]

    def post_downtime(action, payload, *, key):
        token = read_downtimes()["write_context"]["write_token"]
        return app_client.post(
            dt_base + "/" + action,
            json={"request_key": key, "write_token": token, "input": payload},
        )

    reversed_res = post_downtime(
        "create",
        {
            "start_time": "2026-10-01T16:00:00",
            "end_time": "2026-10-01T15:00:00",
            "reason_code": "maintenance",
            "reason_detail": None,
        },
        key="downtime-cmd-reversed-001",
    )
    assert reversed_res.status_code == 422
    assert "停机结束必须晚于开始" in reversed_res.get_json()["error"]["message"]

    for idx, bad_time in enumerate(
        ("2026-10-01 16:00:00", "2026-10-01T16:00", "2026-10-01T16:00:00.000000", "2026-10-01T16:00:00.5"), 1
    ):
        bad_res = post_downtime(
            "create",
            {
                "start_time": bad_time,
                "end_time": "2026-10-01T17:00:00",
                "reason_code": "maintenance",
                "reason_detail": None,
            },
            key=f"downtime-cmd-badtime-{idx:03d}",
        )
        assert bad_res.status_code == 422 and bad_res.get_json()["error"]["code"] == "invalid_input"

    first_res = post_downtime(
        "create",
        {
            "start_time": "2026-10-14T08:00:00",
            "end_time": "2026-10-14T10:00:00",
            "reason_code": "maintenance",
            "reason_detail": "原说明",
        },
        key="downtime-cmd-create-0001",
    )
    assert first_res.status_code == 200 and first_res.get_json()["result"] == "committed"
    target_ref = read_downtimes()["rows"][0]["ref"]

    # 公开写入口拒绝与活跃停机重叠的新增请求。
    overlap_create = post_downtime(
        "create",
        {
            "start_time": "2026-10-14T09:00:00",
            "end_time": "2026-10-14T11:00:00",
            "reason_code": "breakdown",
            "reason_detail": "重叠停机",
        },
        key="downtime-cmd-overlap-001",
    )
    assert overlap_create.status_code == 409
    assert "重叠" in overlap_create.get_json()["error"]["message"]

    # 新增合法非重叠亚秒停机，验证原值与微秒落库及展示排序。
    subsec_res = post_downtime(
        "create",
        {
            "start_time": "2026-10-14T11:00:00.123456",
            "end_time": "2026-10-14T12:00:00.654321",
            "reason_code": "maintenance",
            "reason_detail": "亚秒停机",
        },
        key="downtime-cmd-subsec-0001",
    )
    assert subsec_res.status_code == 200 and subsec_res.get_json()["result"] == "committed"

    # 合法状态下保持窗口不变、仅修改备注正常提交；把窗口改到与另一条活跃停机重叠则拒绝。
    remark_only = post_downtime(
        "update",
        {
            "downtime_ref": target_ref,
            "start_time": "2026-10-14T08:00:00",
            "end_time": "2026-10-14T10:00:00",
            "reason_code": "maintenance",
            "reason_detail": "仅改说明",
        },
        key="downtime-cmd-remark-0001",
    )
    assert remark_only.status_code == 200 and remark_only.get_json()["result"] == "committed"
    rows = read_downtimes()["rows"]
    assert [(row["start_time"], row["end_time"], row["reason_detail"]) for row in rows] == [
        ("2026-10-14 08:00:00", "2026-10-14 10:00:00", "仅改说明"),
        ("2026-10-14 11:00:00.123456", "2026-10-14 12:00:00.654321", "亚秒停机"),
    ]

    overlap_update = post_downtime(
        "update",
        {
            "downtime_ref": target_ref,
            "start_time": "2026-10-14T08:00:00",
            "end_time": "2026-10-14T11:30:00",
            "reason_code": "maintenance",
            "reason_detail": "扩窗重叠",
        },
        key="downtime-cmd-updovl-0001",
    )
    assert overlap_update.status_code == 409
    assert "重叠" in overlap_update.get_json()["error"]["message"]

    expected_start_us = datetime_to_us(datetime(2026, 10, 14, 11, 0, 0, 123456))
    expected_end_us = datetime_to_us(datetime(2026, 10, 14, 12, 0, 0, 654321))
    with closing(sqlite3.connect(db_path)) as conn:
        assert tuple(
            conn.execute(
                "SELECT start_time, end_time, start_us, end_us FROM MachineDowntimes WHERE machine_id='M-DT' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        ) == ("2026-10-14 11:00:00.123456", "2026-10-14 12:00:00.654321", expected_start_us, expected_end_us)


@pytest.mark.parametrize(
    "kind,table,key,code,field",
    (
        ("machine", "Machines", "machine_id", "M-REP", "actual_machine_ref"),
        ("operator", "Operators", "operator_id", "O-REP", "actual_operator_ref"),
    ),
)
def test_active_production_report_revision_blocks_resource_deletion_until_voided(resource_conn, kind, table, key, code, field):
    from core.services.workbench.resource.bulk import WorkbenchResourceBulkService

    conn = resource_conn
    insert_row(conn, table, {key: code, "name": code})
    conn.commit()
    target = identity_for(conn, kind, code)

    op_ref = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs LIMIT 1").fetchone()[0]
    task_row = conn.execute(
        "SELECT s.task_ref, h.plan_ref FROM Schedule s JOIN ScheduleHistory h ON h.version = s.version LIMIT 1"
    ).fetchone()
    assert task_row is not None
    report_ref = ("a" if kind == "machine" else "b") * 48
    revision_ref = ("c" if kind == "machine" else "d") * 48
    void_ref = ("e" if kind == "machine" else "f") * 48
    req_create = f"report-create-{kind}-0001"
    req_void = f"report-void-{kind}-0001"

    from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository

    report_repo = WorkbenchExecutionReportRepository(conn)
    report_values = {
        "actual_start": "2026-10-01T08:00:00",
        "actual_end": "2026-10-01T10:00:00",
        "completed_quantity": 1,
        "effective_processing_hours": 2.0,
        "actual_machine_ref": target.ref if field == "actual_machine_ref" else None,
        "actual_operator_ref": target.ref if field == "actual_operator_ref" else None,
        "remark": "",
    }
    with conn:
        conn.execute(
            """INSERT INTO WorkbenchCommandReceipts(request_key, receipt_ref, action, context_ref, input_json, outcome_json)
            VALUES (?, ?, 'execution.report_create', ?, '{}', '{}')""",
            (req_create, ("1" if kind == "machine" else "2") * 32, op_ref),
        )
        report_repo.append_many(
            [{
                "report_ref": report_ref,
                "report_no": f"BG-{kind.upper()}-001",
                "report_no_generated": False,
                "operation_ref": op_ref,
                "recorded_against_task_ref": task_row["task_ref"],
                "recorded_against_plan_ref": task_row["plan_ref"],
                "source": "manual",
                "recorded_at": "2026-10-01T10:00:00",
                "revision_ref": revision_ref,
                "sequence": 1,
                "previous_revision_ref": None,
                "action": "create",
                "values": report_values,
                "temporary_cover": False,
                "reason": "initial",
                "local_operator": "admin",
                "declared_operator": "admin",
                "revision_at": "2026-10-01T10:00:00",
            }],
            request_key=req_create,
        )

    with pytest.raises(WorkbenchCommandRejected) as exc_info:
        run_resource(conn, kind, "delete", {}, code=code)
    assert exc_info.value.code == "constraint_conflict"

    reader = WorkbenchResourceQueryService(conn, kind)
    bulk_service = WorkbenchResourceBulkService(conn, kind, reader=reader)
    with reader.read_snapshot():
        preview = bulk_service.preview_delete([target.ref], scope=ResourcePageRequest(kind=kind)).as_dict()
    assert preview["summary"]["rejected"] == 1
    assert preview["rows"][0]["errors"][0]["code"] == "constraint_conflict"

    with conn:
        conn.execute(
            """INSERT INTO WorkbenchCommandReceipts(request_key, receipt_ref, action, context_ref, input_json, outcome_json)
            VALUES (?, ?, 'execution.report_void', ?, '{}', '{}')""",
            (req_void, ("3" if kind == "machine" else "4") * 32, report_ref),
        )
        report_repo.append_void(
            {
                "void_fact_ref": void_ref,
                "report_ref": report_ref,
                "original_revision_ref": revision_ref,
                "reason": "voided for test",
                "local_operator": "admin",
                "declared_operator": "admin",
                "recorded_at": "2026-10-01T11:00:00",
            },
            operation_ref=op_ref,
            request_key=req_void,
        )

    with reader.read_snapshot():
        preview_after_void = bulk_service.preview_delete([target.ref], scope=ResourcePageRequest(kind=kind)).as_dict()
    assert preview_after_void["summary"]["rejected"] == 0
    deleted = run_resource(conn, kind, "delete", {}, code=code)
    assert deleted["result"] == "committed"
    assert code not in WorkbenchIdentityRepository(conn).active_map(kind, [code])


def test_unexpected_table_read_failure_logs_the_request_ref_shown_to_the_user(app_client, monkeypatch, caplog):
    """包装成 500 拒绝的未预期错误：日志记下的编号就是用户看到的「下方编号」，原始异常留在日志链里。"""
    import logging

    from web.routes.workbench import resource_table_queries

    def broken(query, token):
        raise RuntimeError("table reader broke")

    monkeypatch.setattr(resource_table_queries, "_resource_table_query", broken)
    with caplog.at_level(logging.ERROR):
        response = app_client.post(BASE + "machine/query", json={})
    assert response.status_code == 500, response.get_data(as_text=True)
    result = response.get_json()
    error = result["error"]
    assert result["committed"] is False
    assert (error["code"], error["message"]) == (
        "storage_failure", "列表没有读出来，数据没有任何改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。")
    record, = [item for item in caplog.records if item.getMessage().startswith("工作台请求失败")]
    assert record.getMessage() == "工作台请求失败 code=storage_failure request_ref=" + error["request_ref"]
    assert isinstance(record.exc_info[1], WorkbenchCommandRejected)
    assert isinstance(record.exc_info[1].__cause__, RuntimeError)


@pytest.mark.parametrize("method,path", [("GET", "bogus"), ("GET", "bogus/" + "a" * 48), ("POST", "bogus/create"),
                                         ("POST", "bogus/" + "a" * 48 + "/update")])
def test_unknown_resource_kind_is_rejected_by_the_entity_routes(app_client, method, path):
    body = {"request_key": "resource-unknown-kind-0001", "write_token": "token", "input": {}} if method == "POST" else None
    response = app_client.open(BASE + path, method=method, json=body)
    assert (response.status_code, response.get_json()["error"]["code"]) == (404, "entity_not_found"), response.get_json()


def test_resource_table_query_honors_explicit_32mib_json_budget_while_default_routes_keep_17mib(app_client):
    import io

    body_18mib = b'{"size":20' + (b" " * (18 * 1024 * 1024)) + b"}"
    ok_response = app_client.post(BASE + "machine/query", data=body_18mib, content_type="application/json")
    assert ok_response.status_code == 200, ok_response.get_data(as_text=True)
    assert ok_response.get_json()["data"]["page"]["size"] == 20

    body_over_32mib = b'{"size":20' + (b" " * (32 * 1024 * 1024)) + b"}"
    cl_response = app_client.post(BASE + "machine/query", data=body_over_32mib, content_type="application/json")
    assert cl_response.status_code == 413
    assert cl_response.get_json()["error"]["code"] == "capacity_exceeded"

    stream_response = app_client.post(
        BASE + "machine/query",
        input_stream=io.BytesIO(body_over_32mib),
        content_type="application/json",
        environ_overrides={"CONTENT_LENGTH": "", "wsgi.input_terminated": True},
    )
    assert stream_response.status_code == 413
    assert stream_response.get_json()["error"]["code"] == "capacity_exceeded"

    default_route_response = app_client.post(
        BASE + "machine/create",
        data=body_18mib,
        content_type="application/json",
    )
    assert default_route_response.status_code == 413
    assert default_route_response.get_json()["error"]["code"] == "invalid_input"


def _counts_from_details(conn, kind, codes):
    """计数的对照：逐条读详情里的对外状态与关系，不经 SQL 状态计数。"""
    from collections import Counter

    from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES

    reader = WorkbenchResourceQueryService(conn, kind)
    with reader.read_snapshot() as scope:
        entities = [scope.detail(identity_for(conn, kind, code).ref).entity for code in codes]
    counts = dict.fromkeys(PUBLIC_STATUS_VALUES[kind], 0)
    counts.update(Counter(entity["status"] for entity in entities))
    counts["total"] = len(entities)
    if kind == "machine":
        counts["groups"] = len({entity["relationships"]["group_ref"] for entity in entities} - {None})
    elif kind == "operator":
        counts["skills"] = sum(len(entity["relationships"]["skill_refs"]) for entity in entities)
    return counts


def test_plain_non_op_type_pages_push_down_scalar_counts_without_facts_or_toolbar_keys(resource_conn, monkeypatch):
    conn = resource_conn
    group_a = create_catalog(conn, "machine_group")
    run_resource(conn, "machine_group", "create", {"business_code": "G2", "label": "G2", "fields": {}})
    group_b = identity_for(conn, "machine_group", "G2")
    insert_row(conn, "Machines", {"machine_id": "M-ACT", "name": "active lathe", "status": "active", "category": "turning"})
    insert_row(conn, "Machines", {"machine_id": "M-MAINT", "name": "maint lathe", "status": "maintain", "category": "turning"})
    insert_row(conn, "Machines", {"machine_id": "M-IDLE", "name": "idle mill", "status": "inactive", "category": "milling"})
    conn.executemany("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES (?, 'OT1')", [("M-ACT",), ("M-MAINT",), ("M-IDLE",)])
    insert_row(conn, "Operators", {"operator_id": "O-LEAVE", "name": "leave operator", "status": "inactive"})
    insert_row(conn, "Operators", {"operator_id": "O-OFF", "name": "disabled operator", "status": "inactive"})
    insert_row(conn, "Suppliers", {"supplier_id": "S-ACT", "name": "active vendor", "status": "active", "default_ext_us": 3 * DAY_US})
    insert_row(conn, "Suppliers", {"supplier_id": "S-PEND", "name": "pending vendor", "status": "inactive", "default_ext_us": 4 * DAY_US})
    insert_row(conn, "Suppliers", {"supplier_id": "S-OFF", "name": "disabled vendor", "status": "inactive", "default_ext_us": 5 * DAY_US})
    conn.execute("UPDATE Machines SET category='turning' WHERE machine_id='M1'")
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id, inactive_reason) VALUES ('O-LEAVE', 'leave'), ('O-OFF', 'disabled')")
    conn.execute("INSERT INTO WorkbenchSupplierProfiles(supplier_id, inactive_reason) VALUES ('S-PEND', 'pending_review'), ('S-OFF', 'disabled')")
    conn.execute("INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES ('O-LEAVE', 'OT1')")
    conn.commit()
    run_resource(conn, "machine", "update", {"relationships": {"group_ref": group_a.ref}}, code="M1")
    run_resource(conn, "machine", "update", {"relationships": {"group_ref": group_b.ref}}, code="M-MAINT")

    cases = (
        ("machine", ResourcePageRequest("machine", size=1), {"active", "inactive", "maintain", "total", "groups"}),
        ("machine", ResourcePageRequest("machine", size=1, status="maintain"), {"active", "inactive", "maintain", "total", "groups"}),
        ("machine", ResourcePageRequest("machine", size=1, query="M-"), {"active", "inactive", "maintain", "total", "groups"}),
        ("operator", ResourcePageRequest("operator", size=1), {"active", "inactive", "leave", "total", "skills"}),
        ("operator", ResourcePageRequest("operator", size=1, status="leave"), {"active", "inactive", "leave", "total", "skills"}),
        ("operator", ResourcePageRequest("operator", size=1, query="O-"), {"active", "inactive", "leave", "total", "skills"}),
        ("supplier", ResourcePageRequest("supplier", size=1), {"active", "inactive", "pending_review", "total"}),
        ("supplier", ResourcePageRequest("supplier", size=1, status="pending_review"), {"active", "inactive", "pending_review", "total"}),
        ("supplier", ResourcePageRequest("supplier", size=1, query="vendor"), {"active", "inactive", "pending_review", "total"}),
    )

    unfiltered_counts = {}
    for kind, req, expected_keys in cases:
        expected_counts = _counts_from_details(conn, kind, WorkbenchResourceQueryRepository(conn).toolbar_keys(req))
        assert set(expected_counts) == expected_keys

        reader = WorkbenchResourceQueryService(conn, kind)
        with monkeypatch.context() as guarded:
            guarded.setattr(
                WorkbenchResourceMetricsRepository,
                "facts",
                lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("MetricsRepository.facts forbidden on plain page")),
            )
            guarded.setattr(
                WorkbenchResourceQueryRepository,
                "toolbar_keys",
                lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("QueryRepository.toolbar_keys forbidden on plain page")),
            )
            with reader.read_snapshot() as scope:
                records, page = scope.page(req)
        assert len(records) <= 1
        assert page["metrics"]["scope"] == "filtered" and "issues" not in page["metrics"]
        assert page["metrics"]["counts"] == expected_counts and page["total"] == expected_counts["total"]
        if req == ResourcePageRequest(kind, size=1):
            unfiltered_counts[kind] = page["metrics"]["counts"]
    assert unfiltered_counts == {
        "machine": {
            "active": 1,
            "inactive": 1,
            "maintain": 2,
            "total": 4,
            "groups": 2,
        },
        "operator": {
            "active": 1,
            "inactive": 2,
            "leave": 1,
            "total": 4,
            "skills": 2,
        },
        "supplier": {
            "active": 1,
            "inactive": 2,
            "pending_review": 1,
            "total": 4,
        },
    }


# 编号顺序、英文代号顺序、中文显示字顺序都和业务序不同：两条路径只要有一条没按共享业务序排，就对不上。
@pytest.mark.parametrize("kind,rows,ascending,descending", [
    ("machine", (("M-A", "inactive"), ("M-B", "active"), ("M-C", "maintain"), ("M-D", "inactive")),
     ["M-B", "M-C", "M-A", "M-D"], ["M-A", "M-D", "M-C", "M-B"]),
    ("operator", (("O-A", "inactive"), ("O-B", "leave"), ("O-C", "active"), ("O-D", "inactive")),
     ["O-C", "O-B", "O-A", "O-D"], ["O-A", "O-D", "O-B", "O-C"]),
    ("supplier", (("S-A", "pending_review"), ("S-B", "inactive"), ("S-C", "active"), ("S-D", "inactive")),
     ["S-C", "S-A", "S-B", "S-D"], ["S-B", "S-D", "S-A", "S-C"]),
    ("material", (("MAT-A", "inactive"), ("MAT-B", "active"), ("MAT-C", "inactive"), ("MAT-D", "active")),
     ["MAT-B", "MAT-D", "MAT-A", "MAT-C"], ["MAT-A", "MAT-C", "MAT-B", "MAT-D"]),
])
def test_status_sort_is_one_business_order_for_plain_pages_and_column_filters(app_client, kind, rows, ascending, descending):
    for code, status in rows:
        _create(app_client, kind, code, fields={"status": status, **({"default_days": 2} if kind == "supplier" else {})})
    for direction, expected in (("asc", ascending), ("desc", descending)):
        plain = _list(app_client, kind, sort="status", direction=direction)["data"]["entities"]
        filtered = app_client.post(BASE + kind + "/query", json={
            "sort": "status", "direction": direction,
            "column_filters": {"business_code": {"mode": "exclude", "values": ["不存在的编号"]}},
        })
        assert filtered.status_code == 200, filtered.get_data(as_text=True)
        assert [entity["business_code"] for entity in plain] == expected
        assert [entity["business_code"] for entity in filtered.get_json()["data"]["entities"]] == expected


def _query_pages(client, kind, body, pages):
    """按 /query 逐页读（第 2 页起带第 1 页的快照），把各页编号接起来。"""
    codes, token = [], None
    for number in range(1, pages + 1):
        response = client.post(BASE + kind + "/query", json=dict(body, page=number, **({"snapshot_ref": token} if token else {})))
        assert response.status_code == 200, response.get_data(as_text=True)
        payload = response.get_json()
        token = payload["meta"]["snapshot_ref"]
        codes.extend(entity["business_code"] for entity in payload["data"]["entities"])
    return codes


def _create_rows(client, kind, rows):
    for number, (code, fields) in enumerate(rows, 1):
        token = _list(client, kind)["data"]["create_context"]["write_token"]
        response = client.post(BASE + kind + "/create", json={
            "request_key": f"resource-table-{kind}-{number:02d}", "write_token": token,
            "input": {"business_code": code, "label": "Name-" + code, "fields": fields}})
        assert response.status_code == 200, response.get_data(as_text=True)


# 只差连续空白或 Unicode 写法的编号与名称，归一化后同键：普通分页（SQL）和列筛选（格子索引）同序，平手按原始编号升序。
@pytest.mark.parametrize("kind", ["machine", "supplier", "material"])
@pytest.mark.parametrize("sort", ["business_code", "label"])
def test_normalized_text_ties_page_in_one_order_for_plain_pages_and_column_filters(app_client, kind, sort):
    fields = {"default_days": 2} if kind == "supplier" else {}
    _create_rows(app_client, kind, [(code, fields) for code in ("K  2", "K 1", "K  1", "K\u00e9", "Ke\u0301")])
    expected = {"asc": ["K  1", "K 1", "K  2", "Ke\u0301", "K\u00e9"],
                "desc": ["Ke\u0301", "K\u00e9", "K  2", "K  1", "K 1"]}
    for direction in ("asc", "desc"):
        body = {"sort": sort, "direction": direction, "size": 2}
        filtered = dict(body, column_filters={"business_code": {"mode": "exclude", "values": ["不存在的编号"]}})
        assert _query_pages(app_client, kind, body, 3) == expected[direction]
        assert _query_pages(app_client, kind, filtered, 3) == expected[direction]


# 数字格排序只看数值，筛选身份带单位：240 kg 与 240 件同序、不同值；计数跟工具栏范围加列筛选走，不跟当前页走；
# 筛选值只按工具栏范围列出，不受本列或别的列筛选影响。
def test_number_cells_sort_by_value_but_filter_and_count_by_unit(app_client):
    _create_rows(app_client, "material", [("U-1", {"stock_qty": 240, "unit": "kg"}), ("U-2", {"stock_qty": 240, "unit": "件"}),
                                          ("U-3", {"stock_qty": 7, "unit": "kg"}), ("U-4", {"stock_qty": 0, "unit": "kg", "status": "inactive"})])
    kg240 = canonical_json({"type": "number", "value": "240", "unit": "kg"})
    assert _query_pages(app_client, "material", {"sort": "stock_qty", "direction": "asc", "size": 1}, 4) == ["U-4", "U-3", "U-1", "U-2"]
    for mode, codes, counts in (
        ("include", ["U-1"], {"total": 1, "active": 1, "inactive": 0, "stock_unknown": 0}),
        ("exclude", ["U-4", "U-3", "U-2"], {"total": 3, "active": 2, "inactive": 1, "stock_unknown": 0}),
    ):
        body = {"sort": "stock_qty", "direction": "asc", "size": 1, "column_filters": {"stock_qty": {"mode": mode, "values": [kg240]}}}
        response = app_client.post(BASE + "material/query", json=dict(body, page=1))
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["data"]["metrics"]["counts"] == counts
        assert _query_pages(app_client, "material", body, len(codes)) == codes
    plain = app_client.post(BASE + "material/query", json={"sort": "stock_qty", "size": 1, "page": 1}).get_json()["data"]
    assert plain["metrics"]["counts"] == {"total": 4, "active": 3, "inactive": 1, "stock_unknown": 0}
    assert plain["page"]["total"] == 4
    facets = app_client.post(BASE + "material/facets", json={
        "scope": {"query": "", "column_filters": {"stock_qty": {"mode": "include", "values": [kg240]}}}, "column": "stock_qty"})
    assert facets.status_code == 200, facets.get_data(as_text=True)
    data = facets.get_json()["data"]
    assert data["row_count"] == 4
    assert [(option["label"], option["count"]) for option in data["options"]] == [
        ("0 kg", 1), ("7 kg", 1), ("240 kg", 1), ("240 件", 1)]


def test_column_filtered_operator_page_and_multi_skill_machine_metrics_are_exact(resource_conn):
    """R3-OD-8 & R3-OD-17b：列筛选人员分页只返回命中人员；单技能人员在多工种设备上仅计入本人具备的工种。"""
    from core.services.workbench.facts.table_cells import text_cell
    from core.services.workbench.resource.metrics import WorkbenchResourceMetricsService

    conn = resource_conn
    insert_row(conn, "OpTypes", {"op_type_id": "OT-MILL", "name": "铣削", "category": "internal"})
    insert_row(conn, "MachineOpTypes", {"machine_id": "M1", "op_type_id": "OT-MILL"})
    insert_row(conn, "Operators", {"operator_id": "O-TURN-ONLY", "name": "仅车削工", "status": "active"})
    conn.execute(
        "INSERT INTO WorkbenchOperatorProfiles(operator_id, shift_profile_id, skills_declared, inactive_reason) "
        "VALUES ('O-TURN-ONLY', NULL, 1, NULL)"
    )
    insert_row(conn, "OperatorSkill", {"operator_id": "O-TURN-ONLY", "op_type_id": "OT1"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O-TURN-ONLY", "machine_id": "M1", "skill_level": "normal", "is_primary": "no"})
    conn.execute("UPDATE Machines SET status='active' WHERE machine_id='M1'")
    conn.commit()

    metrics = WorkbenchResourceMetricsService(conn)
    assert metrics.availability("OT1")["operators"] >= 1
    assert "O-TURN-ONLY" in metrics.available_operators["OT1"]
    assert "O-TURN-ONLY" not in metrics.available_operators["OT-MILL"]
    # 未声明技能（skills_declared=0）的在岗人员被授权在 M1 上时，两个工种均计入可用人员。
    insert_row(conn, "Operators", {"operator_id": "O-UNDECL", "name": "未声明全能工", "status": "active"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O-UNDECL", "machine_id": "M1", "skill_level": "normal", "is_primary": "no"})
    conn.commit()
    metrics_with_undeclared = WorkbenchResourceMetricsService(conn)
    metrics_with_undeclared.availability("OT1")
    assert "O-UNDECL" in metrics_with_undeclared.available_operators["OT1"]
    assert "O-UNDECL" in metrics_with_undeclared.available_operators["OT-MILL"]
    assert "O-TURN-ONLY" not in metrics_with_undeclared.available_operators["OT-MILL"]

    reader = WorkbenchResourceQueryService(conn, "operator")
    with reader.read_snapshot() as scope:
        col_query = ResourcePageRequest(
            "operator",
            column_filters={"label": {"mode": "include", "values": [text_cell("仅车削工").key]}},
        )
        records, page = scope.page(col_query)
    assert page["total"] == 1 and [r.identity.entity_key for r in records] == ["O-TURN-ONLY"]


def test_resource_table_facets_match_table_empty_labels_for_operator_shift_and_op_type_merge_mode(app_client):
    """A16：未配班次人员列筛选分面与主表统一为「跟随全局工作日历」，未配默认周期规则的外协工种统一为「未填写」，按显示词搜索即命中。"""
    _create_rows(app_client, "operator", [("OP-GLOBAL-SHIFT", {"status": "active"})])
    shift_facets = app_client.post(
        BASE + "operator/facets",
        json={"scope": {"query": "OP-GLOBAL-SHIFT"}, "column": "shift_profile_ref", "query": "跟随全局工作日历"},
    )
    assert shift_facets.status_code == 200, shift_facets.get_data(as_text=True)
    shift_options = shift_facets.get_json()["data"]["options"]
    assert [(opt["label"], opt["count"]) for opt in shift_options] == [("跟随全局工作日历", 1)]
    shift_key = shift_options[0]["key"]
    assert shift_key == canonical_json({"type": "relations", "value": []})
    shift_filtered = app_client.post(
        BASE + "operator/query",
        json={"query": "OP-GLOBAL-SHIFT", "column_filters": {"shift_profile_ref": {"mode": "include", "values": [shift_key]}}},
    )
    assert shift_filtered.status_code == 200
    assert [row["business_code"] for row in shift_filtered.get_json()["data"]["entities"]] == ["OP-GLOBAL-SHIFT"]

    _create_rows(app_client, "op_type", [("OT-EXT-NOMODE", {"category": "external"})])
    mode_facets = app_client.post(
        BASE + "op_type/facets",
        json={"scope": {"query": "OT-EXT-NOMODE", "category": "external"}, "column": "default_merge_mode", "query": "未填写"},
    )
    assert mode_facets.status_code == 200, mode_facets.get_data(as_text=True)
    mode_options = mode_facets.get_json()["data"]["options"]
    assert [(opt["label"], opt["count"]) for opt in mode_options] == [("未填写", 1)]
    mode_key = mode_options[0]["key"]
    assert mode_key == canonical_json({"type": "text", "value": None})
    mode_filtered = app_client.post(
        BASE + "op_type/query",
        json={
            "query": "OT-EXT-NOMODE",
            "category": "external",
            "column_filters": {"default_merge_mode": {"mode": "include", "values": [mode_key]}},
        },
    )
    assert mode_filtered.status_code == 200
    assert [row["business_code"] for row in mode_filtered.get_json()["data"]["entities"]] == ["OT-EXT-NOMODE"]

    # 跨语言对账：后端 workbench_terms 与前端 resource-contract.js 共享同一套空关系/默认班次/表单空值文案。
    import json
    from pathlib import Path

    from core.models.workbench_terms import (
        DEFAULT_SHIFT_PROFILE_LABEL,
        EMPTY_FIELD_LABEL,
        EMPTY_RELATION_LABEL,
    )
    from tests._support.node_runtime_support import run_node

    fe_result = run_node(
        ["-"],
        input="""
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
        const ctx = vm.createContext({
          console, Object, Array, String, Number, Boolean, Date, JSON, RegExp, Error, Set, Map,
          __wbStubs: { 'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} } },
        });
        const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js'].map(readSrc), check_combined: false });
        for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
        const C = ctx.__wbRuntime.getModule('resource-contract.js');
        console.log(JSON.stringify({
          shiftLabel: C.emptyRelationLabel('shift_profile_ref'),
          otherLabel: C.emptyRelationLabel('group_ref'),
          emptyMode: C.fieldValue('op_type', 'default_merge_mode', null),
        }));
        """,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert json.loads(fe_result.stdout) == {
        "shiftLabel": DEFAULT_SHIFT_PROFILE_LABEL,
        "otherLabel": EMPTY_RELATION_LABEL,
        "emptyMode": EMPTY_FIELD_LABEL,
    }


def test_resource_metric_basis_only_explains_counts_the_metrics_return(resource_conn):
    """统计卡口径说明按计数键登记：每类统计只带自己实际返回、且需要说明的计数键（页面按计数键取说明）。"""
    bases = {}
    for kind in ("op_type", "machine", "operator", "supplier"):
        reader = WorkbenchResourceQueryService(resource_conn, kind)
        with reader.read_snapshot() as scope:
            _, page = scope.page(ResourcePageRequest(kind, size=1))
        metrics = page["metrics"]
        assert set(metrics["basis"]) == set(metrics["counts"]) & set(_BASIS), kind
        bases[kind] = metrics["basis"]
    assert set(bases["op_type"]) == {"linked_machines", "available_operators", "without_machines", "available_suppliers"}
    assert set(bases["machine"]) == {"groups"}
    assert set(bases["operator"]) == {"skills"}
    assert bases["supplier"] == {}
