"""Default-calendar rules stay read-only before confirmation and persist across services."""

import pytest

from core.models.calendar_periods import DEFAULT_WORK_PERIODS
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_capture
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from tests.workbench.calendar_api_support import (
    BASE,
    WORK,
    assert_error,
    assert_read_failure,
    calendar_api_fixture,  # noqa: F401
    deny_table_reads,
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
        engine = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=()))
        assert engine._policy_for_date("2026-09-10").hours == 7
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
    assert calendar_api.row(saturday) == {"date": saturday, "day_type": "holiday", "efficiency": 1.0,
                                          "allow_normal": "no", "allow_urgent": "no", "remark": "只改备注",
                                          "periods_json": "[]"}


def test_range_preview_read_failure_reports_nothing_committed(calendar_api):
    deny_table_reads(calendar_api.client.application, "WorkCalendar")
    assert_read_failure(calendar_api.preview_response())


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

    # 2. Step-0 已准入原 preview 对象、拿锁前被释放时，锁内 confirm_preview_live 拒绝 stale_write。
    third = calendar_api.preview(start_date="2026-10-14", end_date="2026-10-14")
    orig_commit = WorkbenchCommandService._commit

    def release_before_lock(cmd_svc, *args, **kwargs):
        calendars_preview.release_preview(third["preview_ref"])
        return orig_commit(cmd_svc, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCommandService, "_commit", release_before_lock)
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
    orig_execute = WorkbenchCommandService.execute

    def transient_storage_failure(cmd_svc, *args, **kwargs):
        if fail_once[0]:
            fail_once[0] = False
            raise WorkbenchCommandRejected("storage_failure", "数据库暂时忙，请稍后重试。", 503)
        return orig_execute(cmd_svc, *args, **kwargs)

    from core.models.workbench_command import WorkbenchCommandRejected

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCommandService, "execute", transient_storage_failure)
        transient_resp, replay_body = calendar_api.confirm(sixth)
    assert_error(transient_resp, "storage_failure", 503)
    assert calendar_api.row("2026-10-16") is None

    replayed_resp = calendar_api.client.post(BASE + "/range/confirm", json=replay_body)
    assert replayed_resp.status_code == 200, replayed_resp.get_data(as_text=True)
    assert replayed_resp.get_json()["result"] == "committed"
    assert calendar_api.row("2026-10-16") is not None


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
            "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,remark,periods_json) "
            "VALUES (?,'holiday',1.0,'no','yes','原备注',?)",
            (day, overtime_json),
        )
    resp = calendar_api.save({"note": "仅改备注"}, day=day)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    saved = calendar_api.row(day)
    assert saved["day_type"] == "holiday"
    assert saved["remark"] == "仅改备注"
    assert saved["periods_json"] == overtime_json
