"""外协按件分批回厂：累计件数推出状态；勾选同步时同一张写票、同一事务里逐道写完工报工。"""

from datetime import timedelta

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.source_revisions import PREFLIGHT_SOURCE_KEYS, read_source_revisions
from core.services.workbench.outsourcing.commands import WorkbenchOutsourcingCommandService
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.outsourcing_support import (
    FIRST,
    NOW,
    ROOT,
    SECOND,
    SENT,
    api,
)
from tests.workbench.outsourcing_support import arrival_case as _arrival_case  # noqa: F401
from tests.workbench.scheduler_execution_ledger_support import read_facts
from web.routes.workbench.write_context import admit_write_context, issue_write_context

ONE, BOTH = ("XB1_01",), ("XB1_01", "XB1_02")


def _rejected(action):
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        action()
    return rejected.value


def _stored_receipt(case, ref):
    row = case.conn.execute(
        "SELECT confirmed_state, returned_quantity, last_arrival_at, returned, reason "
        "FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref=?",
        (ref,),
    ).fetchone()
    return tuple(row)


def _stored_facts(case, ref):
    return [tuple(row) for row in case.conn.execute(
        "SELECT confirmed_state, arrival_quantity, arrival_at, reason FROM WorkbenchOutsourcingFacts "
        "WHERE outsourcing_ref=? ORDER BY sequence", (ref,))]


def test_ten_pieces_in_two_synced_arrivals_report_each_leg_and_complete_the_operation(arrival_case):
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    first = case.arrive(ref, 4, FIRST)["data"]
    assert (first["confirmedState"], first["returned_quantity"], first["last_arrival_at"], first["returned"]) == (
        "partially_returned", 4, FIRST, None)
    assert (first["target_quantity"], first["remaining_quantity"]) == (10, 6)
    assert [row["result"] for row in first["production_reports"]] == ["committed"]
    second = case.arrive(ref, 6, SECOND)
    data = second["data"]
    assert (data["confirmedState"], data["returned_quantity"], data["last_arrival_at"], data["returned"]) == (
        "returned", 10, SECOND, SECOND)
    assert (data["target_quantity"], data["remaining_quantity"]) == (10, 0)
    # 第一批从实际发出起算，第二批从上一批实际到货起算；外协报工不带工时与设备人员，经办人同外协登记。
    assert case.reports_of("XB1_01") == [
        (SENT, FIRST, 4, None, None, None, "Shipping clerk"),
        (FIRST, SECOND, 6, None, None, None, "Shipping clerk"),
    ]
    assert _stored_receipt(case, ref) == ("returned", 10, SECOND, SECOND, "外协回厂登记")
    assert _stored_facts(case, ref) == [
        ("in_transit", 0, None, "外协发出登记"),
        ("partially_returned", 4, FIRST, "外协回厂登记"),
        ("returned", 6, SECOND, "外协回厂登记"),
    ]
    fact = read_facts(case.conn, 1)[case.op_id("XB1_01")]
    assert (fact.ledger_execution_state, fact.execution_protection_reasons) == ("complete", ())


def test_synced_arrival_preview_checks_its_reports_at_the_previews_one_time(arrival_case):
    """预检勾选同步的回厂登记：登记和要同步的完工报工都按预检入口那一次的时间核对，不再另取服务墙钟。"""
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]

    def unread_clock():
        raise AssertionError("预检只按入口交来的那一次时间核对")

    writer = WorkbenchOutsourcingCommandService(
        case.conn, clock=unread_clock, actor_provider=lambda: "local-operator", context_factory=issue_write_context
    )
    preview = writer.preview(case.arrival_input(ref, 4, FIRST), now=NOW)
    assert [row["operation_ref"] for row in preview["production_reports"]] == [case.operation_ref("XB1_01")]


def test_synced_arrival_confirmation_takes_one_judgment_time_and_records_at_its_own(arrival_case):
    """确认勾选同步的回厂登记：验票时取的那一次判断时间供登记与同步报工共同核对，落库时间在写锁里另取一次。"""
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    preview = case.preview(case.arrival_input(ref, 4, FIRST))
    readings = []

    def ticking_clock():
        readings.append(NOW + timedelta(seconds=len(readings)))
        return readings[-1]

    writer = WorkbenchOutsourcingCommandService(
        case.conn, clock=ticking_clock, actor_provider=lambda: "local-operator", context_factory=issue_write_context
    )
    token = preview["write_context"]["write_token"]
    data = writer.execute(preview["input"], request_key="outsourcing-one-judgment-time-01",
                          admit_context=lambda subject, action: admit_write_context(token, subject, action))["data"]
    assert [row["result"] for row in data["production_reports"]] == ["committed"]
    assert readings == [NOW, NOW + timedelta(seconds=1)]
    assert data["confirmed_at"] == readings[1].isoformat(timespec="seconds")


def test_short_arrivals_stay_partially_returned_and_an_excess_arrival_is_refused(arrival_case):
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    case.arrive(ref, 4, FIRST, sync=False)
    data = case.arrive(ref, 5, SECOND, sync=False)["data"]
    assert (data["confirmedState"], data["returned_quantity"], data["remaining_quantity"]) == ("partially_returned", 9, 1)
    before = all_rows(case.conn)
    excess = _rejected(lambda: case.preview(case.arrival_input(ref, 2, "2026-09-10T09:00:00", sync=False)))
    assert (excess.code, excess.status, tuple(excess.fields)) == ("invalid_input", 422, ("arrival_quantity",))
    assert str(excess) == "累计回厂 11 件，超过应回的 10 件。请核对件数。"
    assert all_rows(case.conn) == before


def test_merged_process_group_reports_every_member_under_the_one_receipt(arrival_case):
    case = arrival_case(merged=True)
    ref = case.register(BOTH)["outsourcing_ref"]
    # 工艺合并的两道同起同止，部分到货也逐批同步。
    arrivals = [case.arrive(ref, 4, FIRST, key="outsourcing-merged-arrival-01"),
                case.arrive(ref, 6, SECOND, key="outsourcing-merged-arrival-02")]
    for code in BOTH:
        assert case.reports_of(code) == [(SENT, FIRST, 4, None, None, None, "Shipping clerk"),
                                         (FIRST, SECOND, 6, None, None, None, "Shipping clerk")]
    keys = {row[0] for row in case.conn.execute("SELECT request_key FROM WorkbenchProductionReportRevisions")}
    assert keys == {"outsourcing-merged-arrival-01", "outsourcing-merged-arrival-02"}
    # 报工历史的回执号就是这次到货的外协回执。
    for synced in arrivals:
        rows = synced["data"]["production_reports"]
        assert sorted(row["operation_ref"] for row in rows) == sorted(case.operation_ref(code) for code in BOTH)
        for row in rows:
            history = case.reports.report_history(row["report_ref"])["correction_history"]
            assert [entry["receipt_ref"] for entry in history] == [synced["receipt_ref"]]


SEQUENTIAL_REFUSED = ("这几道工序在工艺上有先后，不能共用同一段时间，不能同步生成完工报工。"
                      "请取消勾选只登记物流，再到「现场记录」按实际情况分别补报。")


def test_logistics_merge_of_sequential_operations_refuses_sync_from_the_first_arrival(arrival_case):
    case = arrival_case()
    ref = case.register(BOTH)["outsourcing_ref"]
    before = all_rows(case.conn)
    # 物流合并、工艺不合并的前后两道不能共用一段时间：部分到货就整笔拒绝，登记和报工都不写。
    for quantity in (4, 10):
        refused = _rejected(lambda: case.preview(case.arrival_input(ref, quantity, FIRST)))
        assert (refused.code, refused.status, tuple(refused.fields)) == ("constraint_conflict", 409, ("sync_production_report",))
        assert str(refused) == SEQUENTIAL_REFUSED
    assert all_rows(case.conn) == before
    case.arrive(ref, 4, FIRST, sync=False)
    logistics = case.arrive(ref, 6, SECOND, sync=False)["data"]
    assert (logistics["confirmedState"], logistics["production_reports"]) == ("returned", [])
    assert case.reports_of("XB1_01") == case.reports_of("XB1_02") == []
    # 只登记物流后，到现场记录按实际先后分别补报，前后道都能记下。
    for code, start, end in (("XB1_01", SENT, FIRST), ("XB1_02", FIRST, SECOND)):
        case.reports.command("create", case.reports.task(1, case.op_id(code)),
                             case.reports.external_values(10, actual_start=start, actual_end=end))
        assert case.reports_of(code) == [(start, end, 10, None, None, None, "")]


def test_unscheduled_operation_refuses_sync_with_the_shared_report_rejection(arrival_case):
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    refused = _rejected(lambda: case.preview(case.arrival_input(ref, 4, FIRST)))
    assert (refused.code, refused.status, str(refused)) == (
        "plan_not_writable", 409, "这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。")
    assert tuple(refused.fields) == ("sync_production_report",)
    assert case.arrive(ref, 4, FIRST, sync=False)["data"]["returned_quantity"] == 4
    assert case.reports_of("XB1_01") == []


def test_same_key_replays_the_receipt_and_a_changed_arrival_or_sync_choice_conflicts(arrival_case):
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    preview = case.preview(case.arrival_input(ref, 4, FIRST))
    key = "outsourcing-arrival-replay-01"
    first = case.confirm(preview, key=key)
    replay = case.writer().execute(preview["input"], request_key=key,
                                   admit_context=lambda *_: pytest.fail("committed replay must not resolve the ticket"))
    assert replay["replayed"] is True and replay["receipt_ref"] == first["receipt_ref"]
    for patch in ({"arrival_quantity": 5}, {"sync_production_report": False}):
        conflict = _rejected(lambda: case.confirm(preview, key=key, payload={**preview["input"], **patch}))
        assert conflict.code == "request_key_conflict"
    assert len(case.reports_of("XB1_01")) == 1


def test_a_report_added_after_preview_stales_a_synced_arrival_but_not_a_logistics_one(arrival_case):
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    synced = case.preview(case.arrival_input(ref, 4, FIRST))
    logistics = case.preview(case.arrival_input(ref, 4, FIRST, sync=False))
    task = case.reports.task(1, case.op_id("XB1_01"))
    case.reports.command("create", task, case.reports.external_values(
        1, actual_start=SENT, actual_end="2026-09-07T12:00:00"))
    stale = _rejected(lambda: case.confirm(synced))
    assert (stale.code, stale.status) == ("stale_write", 409)
    assert case.confirm(logistics)["data"]["production_reports"] == []
    assert len(case.reports_of("XB1_01")) == 1


def test_reason_defaults_for_shipping_arrival_and_reconfirmation_but_corrections_need_one(arrival_case):
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    assert _stored_receipt(case, ref)[-1] == "外协发出登记"
    case.arrive(ref, 4, FIRST, sync=False)
    assert _stored_receipt(case, ref)[-1] == "外协回厂登记"
    unchanged = {"outsourcing_ref": ref, "declared_operator": "Inspector"}
    case.confirm(case.preview(unchanged))
    assert _stored_receipt(case, ref)[-1] == "外协核实登记"
    for patch in ({"sent": "2026-09-07T08:00:00"}, {"planned": "2026-09-10T08:00:00"},
                  {"returned_quantity": 5, "last_arrival_at": FIRST}):
        missing = _rejected(lambda: case.preview({**unchanged, **patch}))
        assert (missing.code, missing.status, tuple(missing.fields)) == ("invalid_input", 422, ("reason",))
        assert str(missing) == "改了已登记的内容，请填写更正原因。"
    moved = case.arrival_input(ref, 2, SECOND, sync=False, sent="2026-09-07T08:00:00")
    assert tuple(_rejected(lambda: case.preview(moved)).fields) == ("reason",)
    saved = case.confirm(case.preview({**moved, "reason": "按发货单更正发出时间"}))["data"]
    assert (saved["sent"], saved["returned_quantity"], saved["reason"]) == ("2026-09-07T08:00:00", 6, "按发货单更正发出时间")


def test_count_correction_rederives_the_state_and_leaves_reports_alone(arrival_case):
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    case.arrive(ref, 4, FIRST)
    reports = case.reports_of("XB1_01")
    correct = {"outsourcing_ref": ref, "declared_operator": "Inspector", "reason": "按到货单更正件数"}
    data = case.confirm(case.preview({**correct, "returned_quantity": 10, "last_arrival_at": SECOND}))["data"]
    assert (data["confirmedState"], data["returned_quantity"], data["last_arrival_at"], data["returned"]) == (
        "returned", 10, SECOND, SECOND)
    assert data["production_reports"] == []
    data = case.confirm(case.preview({**correct, "returned_quantity": 0, "last_arrival_at": None}))["data"]
    assert (data["confirmedState"], data["returned_quantity"], data["last_arrival_at"], data["returned"]) == (
        "in_transit", 0, None, None)
    assert _stored_facts(case, ref)[-2:] == [("returned", 0, None, "按到货单更正件数"),
                                            ("in_transit", 0, None, "按到货单更正件数")]
    history = case.history(ref)
    assert [item["before"]["returned_quantity"] for item in history[:2]] == [10, 4]
    assert [item["after"]["returned_quantity"] for item in history] == [0, 10, 4, 0]
    assert [(item["arrival_quantity"], item["arrival_at"]) for item in history] == [
        (0, None), (0, None), (4, FIRST), (0, None)]
    assert case.reports_of("XB1_01") == reports
    together = _rejected(lambda: case.preview({**case.arrival_input(ref, 1, SECOND), "returned_quantity": 1,
                                               "last_arrival_at": FIRST}))
    assert (together.code, together.status) == ("invalid_input", 400)


def test_state_after_arrival_comes_from_the_count_only(arrival_case):
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    case.arrive(ref, 4, FIRST, sync=False)
    chosen = _rejected(lambda: case.preview({"outsourcing_ref": ref, "declared_operator": "Inspector",
                                             "reason": "改状态", "confirmedState": "awaiting_confirmation"}))
    assert (chosen.code, tuple(chosen.fields)) == ("invalid_input", ("confirmedState",))
    early = _rejected(lambda: case.preview(case.arrival_input(ref, 1, "2026-09-08T09:00:00", sync=False)))
    assert (tuple(early.fields), str(early)) == (("arrival_at",), "这次到货时间要晚于上一次到货时间。")


def test_pure_logistics_keeps_scheduling_tickets_while_synced_reports_stale_them(arrival_case):
    assert "outsourcing" not in PREFLIGHT_SOURCE_KEYS
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    before = read_source_revisions(case.conn, PREFLIGHT_SOURCE_KEYS)
    case.arrive(ref, 4, FIRST, sync=False)
    assert read_source_revisions(case.conn, PREFLIGHT_SOURCE_KEYS) == before
    case.arrive(ref, 6, SECOND)
    after = read_source_revisions(case.conn, PREFLIGHT_SOURCE_KEYS)
    assert {key for key in PREFLIGHT_SOURCE_KEYS if after[key] != before[key]} == {"execution_ledger"}


@pytest.mark.parametrize(("patch", "paths", "message"), [
    ({"arrival_at": SENT}, ["arrival_at"], "到货时间要晚于实际发出时间。"),
    ({"arrival_at": "2026-09-11T09:00:00"}, ["arrival_at"], "实际发出和到货时间不能晚于当前时间。"),
    ({"arrival_quantity": 0}, ["arrival_quantity"], "到货数量请填正整数。"),
    ({"arrival_quantity": "4"}, ["arrival_quantity"], "到货数量请填正整数。"),
    ({"sync_production_report": "yes"}, ["sync_production_report"], "同步生成完工报工的选择无效，请刷新页面后重试。"),
], ids=["arrival-early", "arrival-future", "arrival-zero", "arrival-text", "sync-flag"])
def test_http_new_registration_with_an_arrival_points_at_the_arrival_fields(
    arrival_case, monkeypatch, patch, paths, message
):
    case = arrival_case(planned=False)
    client = api(case, monkeypatch)
    payload = case.payload(ONE)
    token = client.post(ROOT + "/receipts/preview", json={"input": payload}).get_json()["data"]["write_context"]["write_token"]
    arriving = {key: value for key, value in payload.items() if key != "confirmedState"}
    arriving.update({"arrival_quantity": 4, "arrival_at": FIRST, "sync_production_report": False, **patch})
    before = all_rows(case.conn)
    for path, body in ((ROOT + "/receipts/preview", {"input": arriving}),
                       (ROOT + "/receipts", {"request_key": "outsourcing-arrival-path-01", "write_token": token,
                                             "input": arriving})):
        response = client.post(path, json=body)
        assert response.status_code == 422, response.get_json()
        error = response.get_json()["error"]
        assert (error["code"], error["message"]) == ("invalid_input", message)
        assert error["fields"] == [{"path": field, "message": message} for field in paths]
    assert all_rows(case.conn) == before


def test_a_report_stales_receipt_detail_and_history_but_not_the_lists(arrival_case, monkeypatch):
    case = arrival_case()
    ref = case.register(ONE)["outsourcing_ref"]
    client = api(case, monkeypatch)
    lists = [(ROOT + "/targets", {"size": 10}), (ROOT + "/receipts", {"size": 10})]
    details = [(f"{ROOT}/receipts/{ref}", {}), (f"{ROOT}/receipts/{ref}/history", {"size": 10})]
    first = {path: client.get(path, query_string=query).get_json() for path, query in lists + details}
    assert first[details[0][0]]["data"]["item"]["reported_quantities"] == {case.operation_ref("XB1_01"): 0}
    # 现场直接报工：只动执行台账，外协列表的读票照常续读，详情与历史并列的已报数量随之过期。
    task = case.reports.task(1, case.op_id("XB1_01"))
    case.reports.command("create", task, case.reports.external_values(3, actual_start=SENT, actual_end=FIRST))
    for path, query in lists + details:
        again = client.get(path, query_string={**query, "snapshot_ref": first[path]["meta"]["snapshot_ref"]})
        expected = 409 if (path, query) in details else 200
        assert again.status_code == expected, (path, again.get_json())
    fresh = client.get(details[0][0]).get_json()["data"]["item"]
    assert fresh["reported_quantities"] == {case.operation_ref("XB1_01"): 3}


def test_editing_sent_time_rejects_after_earliest_arrival_across_all_four_public_paths(arrival_case, monkeypatch):
    """S2：已有登记修改发出时间时必须严格早于最早一笔实收到货，单改/随新到货/随件数更正/随清零四条公开路径均拒且指向 sent。"""
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    client = api(case, monkeypatch)
    base = {"outsourcing_ref": ref, "declared_operator": "Inspector", "reason": "按发货单更正发出时间"}
    stale_payload = {**base, "sent": "2026-09-08T12:00:00"}
    # 尚无到货时先拿一张修改发出时间的真实预检票；随后并发登记首批 09-08 10:00 到货。
    stale_preview = client.post(ROOT + "/receipts/preview", json={"input": stale_payload})
    assert stale_preview.status_code == 200, stale_preview.get_json()
    old_token = stale_preview.get_json()["data"]["write_context"]["write_token"]

    # 首批 09-08 10:00 到 3 件，第二批 09-08 16:00 到 3 件。
    case.arrive(ref, 3, FIRST, sync=False)
    case.arrive(ref, 3, "2026-09-08T16:00:00", sync=False)
    before_facts = _stored_facts(case, ref)
    before_receipt = _stored_receipt(case, ref)

    # 用并发到货前的旧票确认必须返回 409 stale_write，原发出时间不被改写。
    stale_confirm = client.post(ROOT + "/receipts", json={
        "request_key": "s2-stale-sent-edit-01",
        "write_token": old_token,
        "input": stale_payload,
    })
    assert stale_confirm.status_code == 409, stale_confirm.get_json()
    assert stale_confirm.get_json()["error"]["code"] == "stale_write"
    assert case.conn.execute(
        "SELECT sent FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref=?", (ref,)
    ).fetchone()[0] == SENT

    four_paths = [
        ("single-edit", stale_payload),
        ("equal-earliest", {**base, "sent": FIRST}),
        ("with-new-arrival", {**base, "sent": "2026-09-08T12:00:00",
                              "arrival_quantity": 4, "arrival_at": SECOND, "sync_production_report": False}),
        ("with-count-correction", {**base, "sent": "2026-09-08T12:00:00",
                                   "returned_quantity": 8, "last_arrival_at": SECOND}),
        ("with-count-clear", {**base, "sent": "2026-09-08T12:00:00",
                              "returned_quantity": 0, "last_arrival_at": None}),
    ]
    for label, payload in four_paths:
        resp = client.post(ROOT + "/receipts/preview", json={"input": payload})
        assert resp.status_code == 422, (label, resp.get_json())
        err = resp.get_json()["error"]
        assert err["code"] == "invalid_input", (label, err)
        assert [entry["path"] for entry in err["fields"]] == ["sent"], (label, err)
    assert _stored_facts(case, ref) == before_facts and _stored_receipt(case, ref) == before_receipt
    assert case.conn.execute(
        "SELECT sent FROM WorkbenchOutsourcingReceipts WHERE outsourcing_ref=?", (ref,)
    ).fetchone()[0] == SENT

    # 严格早于最早到货 10:00 的发出时间合法。
    earlier = client.post(ROOT + "/receipts/preview", json={"input": {**base, "sent": "2026-09-08T09:59:59"}})
    assert earlier.status_code == 200, earlier.get_json()

    # 仅件数清零后，再单改发出时间到晚于历史最早到货 10:00，依然被拒。
    clear_preview = case.preview({**base, "returned_quantity": 0, "last_arrival_at": None})
    assert case.confirm(clear_preview)["result"] == "committed"
    post_clear = client.post(ROOT + "/receipts/preview", json={"input": {**base, "sent": "2026-09-08T12:00:00"}})
    assert post_clear.status_code == 422
    assert [entry["path"] for entry in post_clear.get_json()["error"]["fields"]] == ["sent"]


def test_editing_sent_time_still_checks_last_arrival_when_only_count_correction_exists(arrival_case, monkeypatch):
    """没有逐批实收事实、仅通过件数更正登记了最近到货时，改发出时间仍受 last_arrival_at 约束。"""
    case = arrival_case(planned=False)
    ref = case.register(ONE)["outsourcing_ref"]
    base = {"outsourcing_ref": ref, "declared_operator": "Inspector", "reason": "补录累计到货"}
    assert case.confirm(case.preview({**base, "returned_quantity": 4, "last_arrival_at": FIRST}))["result"] == "committed"
    client = api(case, monkeypatch)
    resp = client.post(ROOT + "/receipts/preview", json={"input": {**base, "sent": "2026-09-08T12:00:00"}})
    assert resp.status_code == 422, resp.get_json()
    assert [entry["path"] for entry in resp.get_json()["error"]["fields"]] == ["sent"]
