"""Dashboard four-state execution risk, due external dispatches, and single-source handling validation."""

from datetime import datetime
from types import SimpleNamespace

from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from tests._support.gantt_current_js import run_current_js
from tests.workbench.dashboard_external_support import external_case as external_case  # noqa: F401
from tests.workbench.dashboard_support import NOW, api
from tests.workbench.dashboard_support import dashboard_case as dashboard_case  # noqa: F401
from tests.workbench.plan_catalog_support import insert_schedule_row

ROOT = "/api/workbench/v1/dashboard"


def _create_report(case, task_ref, *, as_of, **values):
    machine_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND active=1"
    ).fetchone()[0]
    operator_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND active=1"
    ).fetchone()[0]
    payload = {
        "actual_start": "2026-09-09T08:00:00",
        "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 4,
        "effective_processing_hours": 3.0,
        "actual_machine_ref": machine_ref,
        "actual_operator_ref": operator_ref,
        "remark": "wip report",
        **values,
    }
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    case.counter += 1
    return WorkbenchProductionReportService(case.conn, clock=lambda: as_of).execute(
        "create",
        task_ref,
        payload,
        request_key=f"four-state-report-{case.counter:06d}",
        admit_context=lambda *_: noop,
    )


def _read_dashboard(case, as_of):
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(as_of)
    return reader.project(sources)


def test_healthy_wip_and_future_operations_return_exact_integer_risk_without_gaps(dashboard_case):
    """健康在制（4/16 件完整报工、未超定额、未过计划完工）与未来未开工工序均判正常，不进缺口，risk_count 为精确整数。"""
    case = dashboard_case
    # 将 DB1 设为 16 件、单件 0.625h（冻结定额 10h），计划 09-09 08:00 ~ 09-12 18:00。
    case.conn.execute("UPDATE Batches SET quantity=16 WHERE batch_id='DB1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=2250000000 WHERE id=?", (case.op,))
    case.conn.execute(
        "UPDATE Schedule SET unit_us=2250000000, quantity=16, end_time='2026-09-12T18:00:00', "
        "end_us=(strftime('%s','2026-09-12 18:00:00')*1000000) WHERE version=1 AND op_id=?",
        (case.op,),
    )
    # 新增一道未来工序（planned_start > NOW），0 报工不应算风险也不应进缺口。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('DB2','DP1','Part',10,'2026-09-20','yes')"
    )
    future_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
        "VALUES ('DOP2','DB2',1,'DT1','Turning','internal',3600000000,0)"
    ).lastrowid
    insert_schedule_row(
        case.conn,
        1,
        future_op,
        "2026-09-15T08:00:00",
        "2026-09-16T18:00:00",
        machine_id="DM1",
        operator_id="DO1",
    )
    case.conn.commit()
    wip_task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (case.op,)
    ).fetchone()[0]
    _create_report(
        case,
        wip_task_ref,
        as_of=NOW,
        actual_start="2026-09-09T08:00:00",
        actual_end="2026-09-09T12:00:00",
        completed_quantity=4,
        effective_processing_hours=3.0,
    )

    data = _read_dashboard(case, NOW)
    actual_cat = data["categories"]["actual"]
    assert actual_cat["state"] == "loaded"
    assert actual_cat["risk_count"] == 0
    assert actual_cat["known_risk_count"] == 0
    assert actual_cat["unknown_count"] == 0
    assert actual_cat["evaluation_gaps"] == []
    assert [row for row in data["items"] if row["category"] == "actual"] == []


def test_wip_overrun_uses_frozen_plan_quota_and_separates_gap_from_confirmed_risk(dashboard_case):
    """在制超耗按计划冻结定额判定（不受事后改高定额影响）；同一工序既超耗又另有一张报工缺工时，风险照计入且缺口单列。"""
    case = dashboard_case
    case.conn.execute("UPDATE Batches SET quantity=16 WHERE batch_id='DB1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=2250000000 WHERE id=?", (case.op,))
    case.conn.execute(
        "UPDATE Schedule SET unit_us=2250000000, quantity=16, end_time='2026-09-12T18:00:00', "
        "end_us=(strftime('%s','2026-09-12 18:00:00')*1000000) WHERE version=1 AND op_id=?",
        (case.op,),
    )
    case.conn.commit()
    wip_task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (case.op,)
    ).fetchone()[0]
    # 现场在制仅报 4/16 件但有效工时已达 12.5h（> 10h * 120%）。
    _create_report(
        case,
        wip_task_ref,
        as_of=NOW,
        actual_start="2026-09-08T08:00:00",
        actual_end="2026-09-09T08:00:00",
        completed_quantity=4,
        effective_processing_hours=12.5,
    )
    # 事后把活表定额上调到单件 2.0h（总 32h）并改换型工时，冻结计划基准 10h 仍应判定超耗，且不污染签票 source_revision。
    before_rev = next(row for row in _read_dashboard(case, NOW)["items"] if row["category"] == "actual")["_guard"]["source_revision"]
    case.conn.execute("UPDATE BatchOperations SET unit_us=7200000000, setup_us=5400000000 WHERE id=?", (case.op,))
    case.conn.commit()

    data = _read_dashboard(case, NOW)
    actual_cat = data["categories"]["actual"]
    assert actual_cat["risk_count"] == 1
    assert actual_cat["known_risk_count"] == 1
    assert actual_cat["unknown_count"] == 0
    assert actual_cat["evaluation_gaps"] == []
    actual_item = next(row for row in data["items"] if row["category"] == "actual")
    assert actual_item["_guard"]["source_revision"] == before_rev
    assert actual_item["risk"]["active"] is True
    assert actual_item["risk"]["code"] == "processing_hours_overrun"
    assert actual_item["source"]["hours"] == {
        "effective_processing_hours": 12.5,
        "known_effective_processing_hours": 12.5,
        "unknown_hour_reports": 0,
        "quota_processing_hours": 10.0,
        "overrun": True,
        "basis": "reported_processing_hours_vs_frozen_plan_quota",
        "setup_or_elapsed_hours_included": False,
    }

    # 同一工序追加第二张缺工时的有效报工：已确认超耗照样计入 risk_count / known_risk_count，缺口独立单列进 evaluation_gaps，
    # 且 effective_processing_hours 必须保持 None（绝不把 12.5h 部分小计伪装成完整总工时），同时公开已知小计与待补条数。
    _create_report(
        case,
        wip_task_ref,
        as_of=NOW,
        actual_start="2026-09-09T10:00:00",
        actual_end="2026-09-09T11:00:00",
        completed_quantity=2,
        effective_processing_hours=None,
    )
    mixed = _read_dashboard(case, NOW)
    mixed_cat = mixed["categories"]["actual"]
    assert mixed_cat["risk_count"] == 1
    assert mixed_cat["known_risk_count"] == 1
    assert mixed_cat["unknown_count"] == 0
    assert len(mixed_cat["evaluation_gaps"]) == 1
    assert mixed_cat["evaluation_gaps"][0]["source_ref"] == wip_task_ref
    assert mixed_cat["evaluation_gaps"][0]["code"] == "execution_report_incomplete"
    mixed_item = next(row for row in mixed["items"] if row["category"] == "actual")
    assert mixed_item["source"]["hours"] == {
        "effective_processing_hours": None,
        "known_effective_processing_hours": 12.5,
        "unknown_hour_reports": 1,
        "quota_processing_hours": 10.0,
        "overrun": True,
        "basis": "reported_processing_hours_vs_frozen_plan_quota",
        "setup_or_elapsed_hours_included": False,
    }


def test_unclosed_past_planned_end_triggers_risk_while_missing_hours_before_end_is_gap(dashboard_case):
    """超过 planned_end 未整道完工确认为 unclosed_past_planned_end；未过 planned_end 且缺工时则归入真缺口使 risk_count=None。"""
    case = dashboard_case
    task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (case.op,)
    ).fetchone()[0]
    # 计划 09-09 08:00~10:00，只报 1/2 件，在 NOW=09-10 12:00 已过计划完工且未结案。
    _create_report(case, task_ref, as_of=NOW, completed_quantity=1, effective_processing_hours=0.4)
    overdue_data = _read_dashboard(case, NOW)
    assert overdue_data["categories"]["actual"]["risk_count"] == 1
    assert overdue_data["categories"]["actual"]["evaluation_gaps"] == []
    item = next(row for row in overdue_data["items"] if row["category"] == "actual")
    assert item["risk"]["active"] is True
    assert item["risk"]["code"] == "unclosed_past_planned_end"

    # 在 planned_end 之前（09-09 09:30），如果存在缺工时且未超耗的报工，则风险待核对且进入 evaluation_gaps。
    _create_report(
        case,
        task_ref,
        as_of=datetime(2026, 9, 9, 9, 30),
        actual_start="2026-09-09T09:05:00",
        actual_end="2026-09-09T09:20:00",
        completed_quantity=None,
        effective_processing_hours=None,
    )
    before_end = _read_dashboard(case, datetime(2026, 9, 9, 9, 30))
    cat = before_end["categories"]["actual"]
    assert cat["risk_count"] is None
    assert cat["unknown_count"] == 1
    assert len(cat["evaluation_gaps"]) == 1


def test_external_due_unregistered_items_exclude_future_and_detect_completed_reconciliation_gap(external_case):
    """外协：远期未到期外协排除风险与缺口；到期未登记外协进可跳转待办组并计精确整数；合并组部分登记不掩盖未登记成员；已完工无单进对账缺口。"""
    case = external_case
    xo1_id, xo2_id, xo3_id = [
        case.conn.execute("SELECT id FROM BatchOperations WHERE op_code=?", (code,)).fetchone()[0]
        for code in ("XO1", "XO2", "XO3")
    ]
    # 将 3 道外协工序排入当前正式计划 v1：
    # - XO1: 09-08 ~ 09-09（已到期，稍后登记合并/单工序外协）
    # - XO2: 09-09 ~ 09-12（已到开工时间，未登记 -> 进 unregistered_due_items，overdue_end=False）
    # - XO3: 09-20 ~ 09-22（远期未到期，未登记 -> 直接排除出风险与缺口！）
    insert_schedule_row(case.conn, 1, xo1_id, "2026-09-08T08:00:00", "2026-09-09T18:00:00", supplier_id="XS1")
    insert_schedule_row(case.conn, 1, xo2_id, "2026-09-09T08:00:00", "2026-09-12T18:00:00", supplier_id="XS1")
    insert_schedule_row(case.conn, 1, xo3_id, "2026-09-20T08:00:00", "2026-09-22T18:00:00", supplier_id="XS1")
    # 再加一道到期且已过 planned_end 的未登记外协 XO4。
    xo4_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('XO4','XB1',4,'XT1','Heat treatment','external','XS1',172800000000)"
    ).lastrowid
    insert_schedule_row(case.conn, 1, xo4_id, "2026-09-08T08:00:00", "2026-09-09T18:00:00", supplier_id="XS1")
    case.conn.commit()

    # 登记 XO1（计划回厂 2026-09-12，未超期且已确认状态为 awaiting_return -> 无单据风险）。
    xo1_receipt_ref = case.register(index=1, planned="2026-09-12T18:00:00")

    client = api(case)
    listing = client.get(ROOT).get_json()
    ext = listing["data"]["categories"]["external"]
    assert ext["state"] == "loaded"
    assert ext["receipt_count"] == 1
    assert ext["current_receipt_count"] == 1
    assert ext["unregistered_due_count"] == 2
    assert ext["completed_unregistered_count"] == 0
    assert ext["source_gap_count"] == 0
    assert ext["unknown_count"] == 0
    assert ext["evaluation_gaps"] == []
    assert ext["evaluation_gap_groups"] == []
    # 风险计数为精确整数 2（2 道到期未登记，0 单超期/待确认），远期 XO3 被干净排除！
    assert ext["risk_count"] == 2
    assert ext["known_risk_count"] == 2
    xo2_ref = case.shipments.operation_ref("XO2")
    xo4_ref = case.shipments.operation_ref("XO4")
    due_by_ref = {row["operation_ref"]: row for row in ext["unregistered_due_items"]}
    assert set(due_by_ref) == {xo2_ref, xo4_ref}
    assert due_by_ref[xo2_ref]["overdue_end"] is False
    assert due_by_ref[xo2_ref]["batch_code"] == "XB1"
    assert due_by_ref[xo2_ref]["piece_id"] is None
    assert due_by_ref[xo2_ref]["seq"] == 2
    assert due_by_ref[xo2_ref]["op_code"] == "XO2"
    assert due_by_ref[xo2_ref]["op_type_name"] == "Heat treatment"
    # 待办带上这一版计划基准行冻结的外协供应商（永久编号与名称）。
    xs1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchEntityRefs WHERE kind='supplier' AND entity_key='XS1' AND active=1"
    ).fetchone()[0]
    assert {(row["supplier_ref"], row["supplier_label"]) for row in due_by_ref.values()} == {(xs1_ref, "Supplier")}
    assert due_by_ref[xo4_ref]["overdue_end"] is True
    assert due_by_ref[xo4_ref]["piece_id"] is None
    assert due_by_ref[xo4_ref]["seq"] == 4
    assert due_by_ref[xo4_ref]["op_code"] == "XO4"
    # 未登记待办不写入 WorkbenchDashboardItems（仅真实已登记外协单 XO1 在处置表中有映射）。
    ext_db_refs = [
        row[0]
        for row in case.conn.execute(
            "SELECT outsourcing_ref FROM WorkbenchDashboardItems WHERE category='external'"
        ).fetchall()
    ]
    assert ext_db_refs == [xo1_receipt_ref]

    # 验证前端 ExternalRegistration 渲染到期未登记组，点击「去新增登记」带 batch_ref + operation_ref 跳往 outsourcing。
    program = r"""
const DashboardPanels = h.module('DashboardPanels.jsx').DashboardPanels;
const ext = sourceData.data.categories.external;
const navCalls = [];
const tree = h.render(DashboardPanels.ExternalRegistration, {
  summary: ext,
  navigate: entry => navCalls.push(entry),
});
const text = h.text(tree);
assert(text.includes('到期未见发出登记 · 2 道'), text);
assert(text.includes('工序 2 · Heat treatment · XO2'), text);
assert(text.includes('工序 4 · Heat treatment · XO4'), text);
assert(!text.includes('2+'), 'Never fake plus suffix');
const rows = h.walk(tree).filter(n => n.props && n.props['data-unregistered-due']);
assert.strictEqual(rows.length, 2);
const dueBtns = h.walk(tree).filter(n => n.type === 'button' && h.text(n).trim() === '去新增登记');
assert.strictEqual(dueBtns.length, 2);
assert.strictEqual(dueBtns[0].props['aria-label'], '去新增登记 XB1 工序 4 · Heat treatment · XO4');
assert.strictEqual(dueBtns[1].props['aria-label'], '去新增登记 XB1 工序 2 · Heat treatment · XO2');
dueBtns[0].props.onClick({ preventDefault() {}, stopPropagation() {} });
assert.strictEqual(navCalls.length, 1);
assert.strictEqual(navCalls[0].view, 'outsourcing');
assert.strictEqual(navCalls[0].enabled, true);
assert.strictEqual(navCalls[0].context.batch_ref, ext.unregistered_due_items[0].batch_ref);
assert.strictEqual(navCalls[0].context.operation_ref, ext.unregistered_due_items[0].operation_ref);
return { due_buttons: dueBtns.length, navigated_op: navCalls[0].context.operation_ref };
"""
    assert run_current_js(program, listing)["result"]["due_buttons"] == 2

    # 现场把 XO2 报整道完工却无外协收发单 -> 从 due 转入 completed_unregistered 对账缺口。
    xo2_task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (xo2_id,)
    ).fetchone()[0]
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    WorkbenchProductionReportService(case.conn, clock=lambda: NOW).execute(
        "create",
        xo2_task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-10T09:00:00",
            "completed_quantity": 10,
            "remark": "external done without receipt",
        },
        request_key="ext-completed-no-receipt-01",
        admit_context=lambda *_: noop,
    )
    after_done = client.get(ROOT).get_json()["data"]["categories"]["external"]
    assert after_done["unregistered_due_count"] == 1
    assert [row["operation_ref"] for row in after_done["unregistered_due_items"]] == [xo4_ref]
    assert after_done["completed_unregistered_count"] == 1
    assert after_done["unknown_count"] == 1
    assert after_done["risk_count"] is None
    assert after_done["evaluation_gap_groups"] == [
        {"kind": "completed_unregistered", "label": "已完工未见外协单", "unit": "道", "count": 1}
    ]
    assert after_done["evaluation_gaps"][0]["code"] == "completed_without_outsourcing_receipt"
    assert after_done["evaluation_gaps"][0]["operation_ref"] == xo2_ref


def test_external_due_unregistered_same_seq_pieces_preserve_leading_zeros_and_distinct_labels(external_case):
    """R6-A9：同批同道次双分件（'01' / '02'）到期未登记时保留原分件串与 op_code，可见副标题与按钮 aria-label 同源且互不重名。"""
    case = external_case
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('XB-PIECE','XP1','Part',2,'2026-09-15','yes')"
    )
    p01_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,piece_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('XOP-P01','XB-PIECE','01',10,'XT1','Heat treatment','external','XS1',172800000000)"
    ).lastrowid
    p02_id = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,piece_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('XOP-P02','XB-PIECE','02',10,'XT1','Heat treatment','external','XS1',172800000000)"
    ).lastrowid
    insert_schedule_row(case.conn, 1, p01_id, "2026-09-09T08:00:00", "2026-09-12T18:00:00", supplier_id="XS1")
    insert_schedule_row(case.conn, 1, p02_id, "2026-09-09T09:00:00", "2026-09-12T18:00:00", supplier_id="XS1")
    case.conn.commit()

    p01_ref = case.shipments.operation_ref("XOP-P01")
    p02_ref = case.shipments.operation_ref("XOP-P02")
    listing = api(case).get(ROOT).get_json()
    ext = listing["data"]["categories"]["external"]
    assert ext["unregistered_due_count"] == 2
    due_by_ref = {row["operation_ref"]: row for row in ext["unregistered_due_items"]}
    assert set(due_by_ref) == {p01_ref, p02_ref}
    assert (due_by_ref[p01_ref]["piece_id"], due_by_ref[p01_ref]["op_code"], due_by_ref[p01_ref]["seq"]) == ("01", "XOP-P01", 10)
    assert (due_by_ref[p02_ref]["piece_id"], due_by_ref[p02_ref]["op_code"], due_by_ref[p02_ref]["seq"]) == ("02", "XOP-P02", 10)

    program = r"""
const DashboardPanels = h.module('DashboardPanels.jsx').DashboardPanels;
const ext = sourceData.data.categories.external;
const navCalls = [];
const tree = h.render(DashboardPanels.ExternalRegistration, {
  summary: ext,
  navigate: entry => navCalls.push(entry),
});
const rows = h.walk(tree).filter(n => n.props && n.props['data-unregistered-due']);
assert.strictEqual(rows.length, 2);
const rowTexts = rows.map(r => h.text(r));
assert(rowTexts[0].includes('工序 10 · 分件 01 · Heat treatment · XOP-P01'), rowTexts[0]);
assert(rowTexts[1].includes('工序 10 · 分件 02 · Heat treatment · XOP-P02'), rowTexts[1]);
const dueBtns = h.walk(tree).filter(n => n.type === 'button' && h.text(n).trim() === '去新增登记');
assert.strictEqual(dueBtns.length, 2);
assert.deepStrictEqual(
  dueBtns.map(b => b.props['aria-label']),
  [
    '去新增登记 XB-PIECE 工序 10 · 分件 01 · Heat treatment · XOP-P01',
    '去新增登记 XB-PIECE 工序 10 · 分件 02 · Heat treatment · XOP-P02',
  ],
);
dueBtns[0].props.onClick({ preventDefault() {}, stopPropagation() {} });
dueBtns[1].props.onClick({ preventDefault() {}, stopPropagation() {} });
assert.deepStrictEqual(
  navCalls.map(c => c.context.operation_ref),
  ext.unregistered_due_items.map(item => item.operation_ref),
);
return { count: navCalls.length };
"""
    assert run_current_js(program, listing)["result"]["count"] == 2


def test_dashboard_handling_transition_rules_and_multi_field_422(dashboard_case):
    """后端在条目中下发同源 transition_rules，多必填项缺失时 422 返回全部字段路径供前端同时标红。"""
    client = api(dashboard_case)
    listing = client.get(ROOT).get_json()
    item = listing["data"]["items"][0]
    assert "allowed_transitions" not in item
    rules = item["transition_rules"]
    assert rules["reopen"] is None
    assert rules["transitions"]["new"] == {"backward": False, "required_fields": []}
    assert rules["transitions"]["following"] == {
        "backward": False,
        "required_fields": ["owner", "deadline", "action"],
    }
    assert rules["transitions"]["closed"] == {
        "backward": False,
        "required_fields": [
            "owner",
            "deadline",
            "action",
            "completed_at",
            "completion_evidence",
            "evidence_reference_text",
        ],
    }

    # 提交跟进但全部三项必填项均缺失：422 返回全部三个字段路径。
    res = client.post(
        ROOT + "/items/" + item["item_ref"] + "/transition",
        json={
            "request_key": "multi-missing-01",
            "write_token": item["write_context"]["write_token"],
            "input": {"target_status": "following"},
        },
    )
    assert res.status_code == 422
    assert [entry["path"] for entry in res.get_json()["error"]["fields"]] == ["owner", "deadline", "action"]

    # 直接从待分析切至已关闭且全部 6 项均缺失：单次 422 完整返回全部 6 个字段路径，不再被 3+3 分段遮蔽。
    res_close = client.post(
        ROOT + "/items/" + item["item_ref"] + "/transition",
        json={
            "request_key": "multi-missing-close-01",
            "write_token": item["write_context"]["write_token"],
            "input": {"target_status": "closed"},
        },
    )
    assert res_close.status_code == 422
    assert [entry["path"] for entry in res_close.get_json()["error"]["fields"]] == [
        "owner",
        "deadline",
        "action",
        "completed_at",
        "completion_evidence",
        "evidence_reference_text",
    ]

    # 先推进到待验证，再退回跟进同时清空责任人且不填退回原因：单次 422 同时返回 owner 与 remark。
    ok_await = client.post(
        ROOT + "/items/" + item["item_ref"] + "/transition",
        json={
            "request_key": "advance-awaiting-01",
            "write_token": item["write_context"]["write_token"],
            "input": {
                "target_status": "awaiting_verification",
                "owner": "张三",
                "deadline": "2026-09-15",
                "action": "现场核实",
            },
        },
    )
    assert ok_await.status_code == 200
    fresh_item = next(row for row in client.get(ROOT).get_json()["data"]["items"] if row["item_ref"] == item["item_ref"])
    res_back = client.post(
        ROOT + "/items/" + item["item_ref"] + "/transition",
        json={
            "request_key": "backward-missing-both-01",
            "write_token": fresh_item["write_context"]["write_token"],
            "input": {"target_status": "following", "owner": None},
        },
    )
    assert res_back.status_code == 422
    assert [entry["path"] for entry in res_back.get_json()["error"]["fields"]] == ["owner", "remark"]
