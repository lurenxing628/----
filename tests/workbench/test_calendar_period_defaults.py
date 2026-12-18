"""Default-calendar rules stay read-only before confirmation and persist across services."""

import pytest

from core.models.calendar_periods import DEFAULT_WORK_PERIODS
from tests.workbench.calendar_api_support import (
    BASE,
    WORK,
    assert_error,
    calendar_api_fixture,  # noqa: F401
)

PERIODS = [{"start": "09:00", "end": "12:00", "day_offset": 0},
           {"start": "14:00", "end": "18:00", "day_offset": 0}]


def read(api):
    response = api.client.get(BASE + "/defaults")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["data"]


def write(api, state, periods=PERIODS, key="calendar-defaults-test-00001"):
    return api.client.post(BASE + "/defaults", json={"request_key": key,
        "write_token": state["write_context"]["write_token"], "input": {"periods": periods}})


def test_default_periods_are_readonly_until_confirmed_and_persist_across_services(calendar_api):
    before = calendar_api.state()
    initial = read(calendar_api)
    assert initial["periods"] == DEFAULT_WORK_PERIODS and initial["hours"] == pytest.approx(22 / 3)
    assert calendar_api.state() == before
    explicit = calendar_api.row()
    saved = write(calendar_api, initial)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert saved.get_json()["result"] == "committed"
    assert calendar_api.row() == explicit
    assert read(calendar_api)["periods"] == PERIODS
    day = calendar_api.day("2026-09-10")
    assert day["effective"]["window_start"] == "2026-09-10T09:00:00"
    assert day["fields"]["hours"] == 7 and day["fields"]["periods"] == PERIODS
    with calendar_api.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchCalendarDefaults").fetchone()[0] == 1
    sep = calendar_api.month(2026, 9)
    assert calendar_api.month(2026, 9, snapshot_ref=sep["meta"]["snapshot_ref"])["data"] == sep["data"]
    assert calendar_api.save(WORK, day="2026-10-01").status_code == 200
    stale = calendar_api.client.get(BASE + "/month", query_string={
        "year": 2026, "month": 9, "snapshot_ref": sep["meta"]["snapshot_ref"]})
    assert_error(stale, "snapshot_stale")


def test_unconfigured_weekend_saves_note_only_as_holiday(calendar_api):
    saturday = "2026-09-12"
    assert calendar_api.row(saturday) is None
    saved = calendar_api.save({"note": "只改备注"}, day=saturday)
    assert saved.status_code == 200, saved.get_data(as_text=True)
    assert saved.get_json()["result"] == "committed"
    # 默认周末按假期存：不上班，两个优先级都不可排产，备注是这次填的。
    assert calendar_api.row(saturday) == {"date": saturday, "day_type": "holiday", "efficiency_bp": 10000,
                                          "allow_normal": "no", "allow_urgent": "no", "remark": "只改备注",
                                          "periods_json": "[]"}


def test_range_preview_takes_one_reading_of_the_app_clock_across_midnight(calendar_api):
    from datetime import datetime, timedelta

    from web.runtime_host import install_wall_clock

    readings = []

    def clock():
        # Every reading moves one second on, crossing midnight after the first.
        readings.append(datetime(2026, 10, 7, 23, 59, 59, 900000) + timedelta(seconds=len(readings)))
        return readings[-1]

    install_wall_clock(calendar_api.client.application, clock)
    response = calendar_api.preview_response()
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert len(readings) == 1
    assert body["data"]["created_at"] == body["meta"]["as_of"] == "2026-10-07T23:59:59"
    assert body["data"]["expires_at"] == "2026-10-08T00:14:59"


def test_range_preview_takes_policy_days_again_only_for_the_days_it_changes(calendar_api, monkeypatch):
    """范围预览读事务外一次取回范围内逐日的全局策略日；行有变化的日子再按写入后的行取一次，一天都不变时不再调内核。"""
    from core.services.workbench.facts.project_frame import ProjectFrame

    frames = []
    run = ProjectFrame.run
    monkeypatch.setattr(ProjectFrame, "run", lambda frame: frames.append(frame) or run(frame))
    changed = calendar_api.preview(start_date="2026-10-12", end_date="2026-10-13")
    assert [day["changed"] for day in changed["days"]] == [True, True] and len(frames) == 2
    confirmed, _body = calendar_api.confirm(changed)
    assert confirmed.status_code == 200, confirmed.get_data(as_text=True)
    frames.clear()
    unchanged = calendar_api.preview(start_date="2026-10-12", end_date="2026-10-13")
    assert [day["changed"] for day in unchanged["days"]] == [False, False] and len(frames) == 1


def test_range_confirm_unifies_expired_and_missing_preview_to_stale_write_and_keeps_fact_drift_snapshot_stale(
    calendar_api,
):
    from datetime import datetime, timedelta

    from web.runtime_host import install_wall_clock

    now = [datetime(2026, 10, 7, 10, 0, 0)]
    install_wall_clock(calendar_api.client.application, lambda: now[0])

    # 1. 预览票留在内存表内但时钟越过 TTL：统一返回 409 stale_write 并清理登记表。
    expired_preview = calendar_api.preview(start_date="2026-10-12", end_date="2026-10-12")
    now[0] = now[0] + timedelta(minutes=15)
    expired_resp, _ = calendar_api.confirm(expired_preview)
    assert_error(expired_resp, "stale_write", 409)

    # 2. 已清理/不存在的预览票同样返回 409 stale_write（不再分裂为 snapshot_stale）。
    missing_resp, _ = calendar_api.confirm(expired_preview)
    assert_error(missing_resp, "stale_write", 409)

    # 3. 预览票仍存活但范围内日期事实变化：领域复核仍返回 409 snapshot_stale。
    fresh_preview = calendar_api.preview(start_date="2026-10-12", end_date="2026-10-12")
    assert calendar_api.save({**WORK, "note": "并发修改"}, day="2026-10-12").status_code == 200
    drifted_resp, _ = calendar_api.confirm(fresh_preview)
    assert_error(drifted_resp, "snapshot_stale", 409)


def test_range_preview_release_replace_and_in_lock_confirm_live(calendar_api, monkeypatch):
    """F1：日历范围预览支持 replace_preview_ref 与 /range/release 归还槽位，确认锁内通过 confirm_preview_live 复用原对象。"""
    from core.services.workbench.commands import WorkbenchCommandService
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from web.routes.workbench import calendars_preview

    # 1. 达到容量上限时，传 replace_preview_ref 与调 /range/release 均能及时归还槽位。
    monkeypatch.setattr(calendars_preview, "_MAX_PREVIEWS", 1)
    first = calendar_api.preview(start_date="2026-10-12", end_date="2026-10-12")
    full = calendar_api.preview_response(start_date="2026-10-13", end_date="2026-10-13")
    assert_error(full, "preview_capacity", 503)

    replaced_resp = calendar_api.client.post(
        BASE + "/range/preview",
        json={
            "input": {"start_date": "2026-10-13", "end_date": "2026-10-13", "scope": "all",
                      "operation": "upsert", "fields": WORK.copy()},
            "replace_preview_ref": first["preview_ref"],
        },
    )
    assert replaced_resp.status_code == 200, replaced_resp.get_data(as_text=True)
    second = replaced_resp.get_json()["data"]

    # 被替换的旧预览确认时拒绝 stale_write。
    stale_first, _ = calendar_api.confirm(first)
    assert_error(stale_first, "stale_write", 409)

    # 显式调 /range/release 归还当前预览槽位，幂等且立即腾出容量。
    released = calendar_api.client.post(BASE + "/range/release", json={"input": {"preview_ref": second["preview_ref"]}})
    assert released.status_code == 200 and released.get_json()["data"] == {"released": True}
    released_again = calendar_api.client.post(
        BASE + "/range/release", json={"input": {"preview_ref": second["preview_ref"]}}
    )
    assert released_again.status_code == 200 and released_again.get_json()["data"] == {"released": True}

    bad_release = calendar_api.client.post(BASE + "/range/release", json={"input": {"preview_ref": []}})
    assert_error(bad_release, "invalid_input", 400)

    # 2. Step-0 已准入原 preview 对象、读事务外准备完写入后拿锁前被释放时，锁内 confirm_preview_live 拒绝 stale_write。
    third = calendar_api.preview(start_date="2026-10-14", end_date="2026-10-14")
    orig_prepare = WorkbenchCalendarService.prepare_range_confirm

    def release_before_lock(domain, preview):
        prepared = orig_prepare(domain, preview)
        calendars_preview.release_preview(third["preview_ref"])
        return prepared

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCalendarService, "prepare_range_confirm", release_before_lock)
        evicted, _ = calendar_api.confirm(third)
    assert_error(evicted, "stale_write", 409)
    assert calendar_api.row("2026-10-14") is None

    # 3. 正常确认直交原 preview，成功落库并释放槽位。
    fourth = calendar_api.preview(start_date="2026-10-14", end_date="2026-10-14")
    ok_resp, _ = calendar_api.confirm(fourth)
    assert ok_resp.status_code == 200 and ok_resp.get_json()["result"] == "committed"
    assert calendar_api.row("2026-10-14") is not None

    # 4. MAJOR 3 + OD1：确认因事实漂移抛出已确认拒绝（409 snapshot_stale）时立即回收 preview_ref 槽位。
    fifth = calendar_api.preview(start_date="2026-10-15", end_date="2026-10-15")
    assert calendar_api.save({**WORK, "note": "并发写入"}, day="2026-10-15").status_code == 200
    drifted_resp, _ = calendar_api.confirm(fifth)
    assert_error(drifted_resp, "snapshot_stale", 409)
    # 槽位已立即释放，_MAX_PREVIEWS=1 下可直接发起新预览而不报 503 preview_capacity。
    sixth = calendar_api.preview(start_date="2026-10-16", end_date="2026-10-16")
    assert sixth["preview_ref"]
    # 被回收的 fifth 再次确认返 stale_write。
    reconfirm_fifth, _ = calendar_api.confirm(fifth)
    assert_error(reconfirm_fifth, "stale_write", 409)

    # 5. MAJOR 4：确认遇到 >=500 瞬态错误（如写锁竞争转化的 storage_failure）时保留内存租约，
    # 供同键 replay() 先查回执、未命中时凭存活租约完成确认。
    fail_once = [True]
    orig_execute = WorkbenchCommandService.execute_prefetched

    def transient_storage_failure(cmd_svc, *args, **kwargs):
        if fail_once[0]:
            fail_once[0] = False
            raise WorkbenchCommandRejected("storage_failure", "数据库暂时忙，请稍后重试。", 503)
        return orig_execute(cmd_svc, *args, **kwargs)

    from core.models.workbench_command import WorkbenchCommandRejected

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCommandService, "execute_prefetched", transient_storage_failure)
        transient_resp, replay_body = calendar_api.confirm(sixth)
    assert_error(transient_resp, "storage_failure", 503)
    assert calendar_api.row("2026-10-16") is None

    replayed_resp = calendar_api.client.post(BASE + "/range/confirm", json=replay_body)
    assert replayed_resp.status_code == 200, replayed_resp.get_data(as_text=True)
    assert replayed_resp.get_json()["result"] == "committed"
    assert calendar_api.row("2026-10-16") is not None


@pytest.mark.parametrize("drifts", [1, 2], ids=["unrelated-commit-retries", "drift-twice-stale"])
def test_range_confirm_prepares_outside_any_transaction_while_another_writer_commits(calendar_api, monkeypatch, drifts):
    """三段式范围确认：读事务外核对并准备写入时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认 DELETE
    回滚日志模式下另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。那次提交推进了写入标记：
    漂移一轮时锁外重读重算后照常提交，新增日期带回 AFTER INSERT 触发器生成的永久编号；连续两轮漂移返回 snapshot_stale，
    日历和命令回执一行都不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    days = ["2026-10-19", "2026-10-20"]
    preview = calendar_api.preview(start_date=days[0], end_date=days[-1])
    db_path = calendar_api.client.application.config["DATABASE_PATH"]
    windows = []
    prepare = WorkbenchCalendarService._preview_days

    def prepare_outside_transactions(domain, *args, **kwargs):
        window = {"in_transaction": has_active_transaction_on_current_thread() or domain.conn.in_transaction, "sql": []}
        domain.conn.set_trace_callback(window["sql"].append)
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(db_path, timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    window["journal_mode"] = other.execute("PRAGMA journal_mode").fetchone()[0]
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return prepare(domain, *args, **kwargs)
        finally:
            domain.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(WorkbenchCalendarService, "_preview_days", prepare_outside_transactions)
    response, body = calendar_api.confirm(preview)

    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * 2
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    with calendar_api.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM Operators WHERE operator_id LIKE 'LOCK-FREE-%'").fetchone()[0] == drifts
        receipts = conn.execute("SELECT COUNT(*) FROM WorkbenchCommandReceipts WHERE request_key=?",
                                (body["request_key"],)).fetchone()[0]
        refs = dict(conn.execute(
            "SELECT entity_key, ref FROM WorkbenchEntityRefs WHERE kind='calendar' AND active=1 AND entity_key IN (?,?)",
            days).fetchall())
    if drifts == 1:
        assert response.status_code == 200, response.get_data(as_text=True)
        result = response.get_json()
        assert result["result"] == "committed" and receipts == 1
        assert {item["date"]: item["calendar_ref"] for item in result["data"]["dates"]} == refs
        assert sorted(refs) == days and all(calendar_api.row(day) is not None for day in days)
    else:
        assert_error(response, "snapshot_stale", 409)
        assert receipts == 0 and refs == {}
        assert all(calendar_api.row(day) is None for day in days)


def test_real_create_app_calendar_range_release_skips_maintenance_db_and_idle_hook(db_env, monkeypatch):
    """MINOR 6：真实 create_app() 下 POST /calendar/range/release 在维护锁活跃时仍可 200 释放、
    不打开数据库连接、且不触发空闲维护检查。"""
    from types import SimpleNamespace

    from app import create_app
    from core.infrastructure.maintenance_lock import maintenance_window
    from web.bootstrap import factory

    app = create_app()
    connect_calls = []
    orig_get_connection = factory.get_connection
    monkeypatch.setattr(
        factory,
        "get_connection",
        lambda *args, **kwargs: connect_calls.append(args) or orig_get_connection(*args, **kwargs),
    )
    idle_checks = []
    app.extensions["workbench_run_runtime"] = SimpleNamespace(
        ready=True,
        request_maintenance_check=lambda: idle_checks.append("check"),
    )
    client = app.test_client()

    with maintenance_window(app.config["DATABASE_PATH"], logger=app.logger, action="test_release_bypass"):
        resp = client.post(
            BASE + "/range/release",
            json={"input": {"preview_ref": "a" * 32}},
        )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["data"] == {"released": True}
    assert connect_calls == []
    assert idle_checks == []


def test_sparse_note_patch_preserves_overtime_periods_on_holiday_row(calendar_api):
    """MINOR 5：存量带加班工时的假期（day_type='holiday' 且 periods_json 非空）收到仅改备注的稀疏补丁时保留原时段。"""
    day = "2026-10-18"
    overtime_json = '[{"start":"09:00","end":"12:00","day_offset":0}]'
    with calendar_api.db() as conn:
        conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES (?,'holiday',10000,'no','yes','原备注',?)",
            (day, overtime_json),
        )
    resp = calendar_api.save({"note": "仅改备注"}, day=day)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    saved = calendar_api.row(day)
    assert saved["day_type"] == "holiday"
    assert saved["remark"] == "仅改备注"
    assert saved["periods_json"] == overtime_json


def _period(start, end, day_offset=0):
    return {"start": start, "end": end, "day_offset": day_offset}


# 前端不再判时段合法性：每类非法时段都由服务端同一条时段准入按各入口自己的字段路径拒绝。
_INVALID_PERIODS = [
    pytest.param([_period("08:00", "12:00"), _period("11:00", "16:00")], "工作时段应按时间先后填写，不能重叠。", id="overlap"),
    pytest.param([_period("08:00", "16:00", 1)], "首段须从当天开始，后续时段可选择当天或次日。", id="first-next-day"),
    pytest.param([_period("08:00", "20:00"), _period("06:00", "10:00", 1)], "一天的全部工作时段不能跨越超过 24 小时。",
                 id="over-24h"),
    pytest.param([_period(f"{hour:02d}:00", f"{hour:02d}:30") for hour in range(9)], "工作时段必须逐段填写，每天最多 8 段。",
                 id="over-8-periods"),
    pytest.param([{"end": "16:00", "day_offset": 0}], "工作时段请填写小时和分钟，例如 08:00。", id="missing-start"),
]


def _operator_ref(api):
    with api.db() as conn:
        conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('OP-PERIODS','时段校验','active')")
        return conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND entity_key='OP-PERIODS' "
                            "AND active=1").fetchone()["ref"]


def _global_day(api):
    return lambda periods: api.save({**WORK, "periods": periods}), "fields.periods"


def _global_range(api):
    return lambda periods: api.preview_response(fields={**WORK, "periods": periods}), "fields.periods"


def _operator_day(api):
    base = "/api/workbench/v1/entities/operator/" + _operator_ref(api) + "/calendar/"
    token = api.client.get(base + "month", query_string={"year": 2026, "month": 10}).get_json()["data"]["write_context"]["write_token"]
    return lambda periods: api.client.post(base + "upsert", json={
        "request_key": "operator-periods-invalid-1", "write_token": token,
        "input": {"date": "2026-10-05", "fields": {**WORK, "periods": periods}}}), "fields.periods"


def _operator_range(api):
    base = "/api/workbench/v1/entities/operator/" + _operator_ref(api) + "/calendar/"
    return lambda periods: api.client.post(base + "range-preview", json={"input": {
        "start_date": "2026-10-01", "end_date": "2026-10-07", "scope": "all", "operation": "upsert",
        "fields": {**WORK, "periods": periods}}}), "fields.periods"


def _defaults(api):
    return lambda periods: write(api, read(api), periods), "periods"


def _shift_profile(api):
    entities = "/api/workbench/v1/entities/shift_profile"
    token = api.client.get(entities).get_json()["data"]["create_context"]["write_token"]
    return lambda periods: api.client.post(entities + "/create", json={
        "request_key": "shift-profile-periods-invalid-1", "write_token": token,
        "input": {"business_code": "BAD", "label": "bad", "fields": {
            "anchor_date": "2026-09-09", "cycle_days": 1,
            "pattern": [{"day_offset": 0, "is_rest": False, "periods": periods}]}}}), "fields.pattern.0.periods"


@pytest.mark.parametrize("entry", [_global_day, _global_range, _operator_day, _operator_range, _defaults, _shift_profile],
                         ids=["global-day", "global-range-preview", "operator-day", "operator-range-preview",
                              "default-periods", "shift-profile"])
@pytest.mark.parametrize(("periods", "message"), _INVALID_PERIODS)
def test_every_period_entry_rejects_invalid_periods_on_its_own_field_path(calendar_api, entry, periods, message):
    submit, path = entry(calendar_api)
    before = calendar_api.state()
    error = assert_error(submit(periods), "invalid_input", status=422)["error"]
    assert error["message"] == message
    assert error["fields"] == [{"path": path, "message": message}]
    assert calendar_api.state() == before
