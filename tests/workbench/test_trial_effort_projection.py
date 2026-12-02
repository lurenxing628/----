"""Real trial slots save requirements independently of unchanged geometry."""

from copy import deepcopy

from core.models.workbench_trial_codec import load_object
from core.models.workbench_trial_scenario_archive import OMITTED_SCENARIO_KEYS
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.trial_origin import TrialOrigin
from core.services.workbench.facts.trial_policy import load_draft_admission
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario
from core.services.workbench.trial.effort import slot_operation_types
from core.services.workbench.trial.preparation import (
    apply_preparation,
    preparation_projection,
)
from core.services.workbench.trial.projection import unplanned_operations
from tests._support.gantt_current_js import run_current_js
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.trial_support import candidate, change, create, service
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def compact_scenario_snapshot(snapshot):
    result = {key: value for key, value in snapshot.items() if key not in OMITTED_SCENARIO_KEYS}
    result["comparison"] = {key: value for key, value in snapshot["comparison"].items() if key != "preparation_common"}
    result["unplanned_operations"] = [
        {key: value for key, value in item.items() if key != "operation_effort"}
        for item in snapshot["unplanned_operations"]
    ]
    # 绑回来源草稿行之前的保存任务只有所在行的三列与保存时的执行状态、保护判定，其余读取时重新投影。
    result["tasks"] = [
        {key: row[key] for key in ("row_ref", "task_ref", "source_row_ref", "execution", "locked")}
        for row in snapshot["tasks"]
    ]
    return result


def test_new_trial_slot_persists_the_same_requirement_used_for_calendar_math(trial_case):
    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=0.5 WHERE id=?", (case.op_id,))
    case.conn.commit()
    draft = create(case)
    assert draft["operation_effort"] is None
    adjusted = change(case, draft, start="2026-09-09T12:00:00")["data"]
    task, = adjusted["tasks"]
    assert task["end"] == "2026-09-09T15:30:00"
    effort, = adjusted["operation_effort"]["items"]
    assert effort["operation_ref"] == task["operation_ref"]
    assert effort["setup_standard_hours"] == 2 and effort["processing_standard_hours"] == 1.5
    assert effort["required_standard_hours"] == 3.5
    assert effort["target_quantity"] == effort["execution_target_quantity"] == effort["remaining_quantity"] == 3
    assert effort["quantity_basis"] == effort["execution_quantity_basis"] == "batch"
    assert effort["setup_state"] == "pending"
    projected = task["operation_effort"]
    assert projected["before"]["setup_standard_hours"] is None
    assert projected["before"]["standard"]["standard_total_hours"] == 3.5
    assert projected["after"]["setup_standard_hours"] == 2
    assert adjusted["comparison"]["preparation_common"]["after"]["scheduled_setup_hours"]["value"] == 2
    assert adjusted["comparison"]["changeover_common"]["before"]["count"] is None
    assert adjusted["comparison"]["changeover_common"]["after"]["count"] == 0
    run_current_js(r"""
const TrialResults = h.module('TrialResults.jsx').default,
  TrialGantt = h.module('TrialGantt.jsx').default, TrialExport = h.module('TrialExport.js').default;
const data = sourceData;
const tree = h.render(TrialResults.Preparation, {data, name: TrialGantt.resourceNames(data), onSelect() {}}), text = h.text(tree);
assert(text.includes('准备标准工时') && text.includes('合计'));
const requirementDetail = h.walk(tree).find(node => node.type === 'details' && h.text(node) === '工时详情');
assert(requirementDetail && h.text({...requirementDetail, props:{...requirementDetail.props, open:true}}).includes('当前试调需求'));
const retained = h.walk(tree).find(node => node.type === 'details' && h.text(node) === '保留安排与报工工序');
assert(retained && h.text({...retained, props:{...retained.props, open:true}}).includes('保留原安排'));
assert(text.includes('工种切换次数') && h.text({...requirementDetail, props:{...requirementDetail.props, open:true}}).includes('需求未保存'));
// 没有未安排工序时，“其他未安排”是零成员的统计组：两侧按真实值写 0，与方案对比一致。
const common = data.comparison.preparation_common;
assert(['before', 'after'].every(side => common[side].unplanned_setup_hours.total_count === 0 && common[side].unplanned_setup_hours.value === 0));
const summaryRows = h.walk(h.walk(tree).find(node => node.type === 'table' && node.props['aria-label'] === '准备需求汇总')).find(node => node.type === 'tbody').children;
const emptyGroup = summaryRows.find(row => h.text(row.children[0]) === '其他未安排准备标准工时');
assert.deepEqual(emptyGroup.children.slice(1, 3).map(cell => h.text(cell)), ['0', '0']);
const requirement = TrialExport.preparation(data), switches = TrialExport.changeovers(data), legacy = TrialExport.csv(data);
assert(requirement.text.includes('归档单件标准（小时）') && requirement.text.includes('本次执行目标量'));
assert(switches.text.includes('前工序编号') && switches.text.includes('汇总'));
assert(legacy.text.includes('工种切换次数（次）') && !legacy.text.includes('换型次数'));
// 方案状态与约束检查走共同词表，CSV 和页面一样显示中文，不输出原码。
assert(legacy.text.includes(',"可继续试调",'));
const table = output => output.text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
// 正式计划来源名带版本：对比基准方案一格与核对提示同一个名字。
const compared = table(legacy), base = compared[0].indexOf('对比基准方案'), hint = compared[0].indexOf('核对提示');
assert.equal(compared[1][base], '正式采用方案 · v1');
assert(compared[1][hint].startsWith('对比方案：正式采用方案 · v1；'), compared[1][hint]);
// 准备需求的完整性按工时资料状态写，核过没有缺项写“无”。
const prepared = table(requirement), side = prepared[0].indexOf('安排侧'), state = prepared[0].indexOf('完整性'), gaps = prepared[0].indexOf('缺项说明');
const current = prepared.find(row => row[side] === '当前试调');
assert.deepEqual([current[state], current[gaps]], ['完整', '无']);
return {shipped_contract:true, preparation_panel:true, csv_exports:true};
""", adjusted)
    stored = load_object(case.conn.execute("SELECT current_json FROM WorkbenchTrialRows WHERE task_ref=?", (task["task_ref"],)).fetchone()[0])
    assert stored["operation_effort"] == effort
    saved = service(case.conn).save(draft["draft_ref"], {"name": "Saved preparation"},
                                   adjusted["write_context"]["write_token"], "trial-effort-save-01")["data"]
    scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    reread, rows = scenario.saved, scenario.rows
    assert reread["operation_effort"] == saved["operation_effort"] == adjusted["operation_effort"]
    assert rows[0]["current"]["operation_effort"] == effort


def test_external_new_trial_slot_persists_execution_target_and_basis(trial_case):
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(
            group_id="EG",
            part_no="P1",
            start_seq=2,
            end_seq=2,
            merge_mode="separate",
            total_days=None,
            supplier_id="S1",
        ),
    )
    insert_row(
        case.conn,
        "PartOperations",
        dict(
            part_no="P1",
            seq=2,
            op_type_id="EXT",
            op_type_name="Heat treatment",
            source="external",
            supplier_id="S1",
            ext_group_id="EG",
            ext_days=2,
            setup_hours=None,
            unit_hours=None,
            status="active",
        ),
    )
    external = case.operation(
        seq=2,
        op_type_id="EXT",
        op_type_name="Heat treatment",
        source="external",
        supplier_id="S1",
        machine_id=None,
        operator_id=None,
        setup_hours=None,
        unit_hours=None,
        ext_days=2,
    )
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": external,
                "machine_id": None,
                "operator_id": None,
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-11T11:00:00",
            },
        ],
    )
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="trial-ext-effort-create-01")
    ext_index = next(index for index, row in enumerate(draft["tasks"]) if row["source"] == "external")
    moved = change(
        case,
        draft,
        start="2026-09-12T11:00:00",
        machine=None,
        operator=None,
        task=ext_index,
        key="trial-ext-effort-change-01",
    )["data"]
    ext_task = moved["tasks"][ext_index]
    ext_effort = {item["operation_ref"]: item for item in moved["operation_effort"]["items"]}[ext_task["operation_ref"]]
    assert ext_effort["external_cycle_days"] == 2
    assert ext_effort["execution_target_quantity"] == ext_effort["remaining_quantity"] == 3
    assert ext_effort["execution_quantity_basis"] == "batch"
    assert ext_effort["external_merge_mode"] == "separate"
    # 试调准备需求 CSV 的外协合并规则写中文；自制工序留空。
    run_current_js(r"""
const TrialExport = h.module('TrialExport.js').default, data = sourceData.data, ext = sourceData.ext;
const text = TrialExport.preparation(data).text, csv = text.trim().split('\r\n').map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const head = csv[0], rule = head.indexOf('外协合并规则'), side = head.indexOf('安排侧'), op = head.indexOf('工序编号');
const rules = csv.slice(1).map(row => [row[op] === data.tasks[ext].operation_ref, row[side], row[rule]]);
assert.deepEqual(rules.filter(([external, at]) => external && at === '当前试调').map(([, , value]) => value), ['分别设置']);
assert(rules.filter(([external]) => !external).every(([, , value]) => value === ''), '自制工序的外协合并规则留空');
assert(!text.includes('separate') && !text.includes('merged'), '导出不外显合并规则内部码');
// 外协工序的完整性与页面工时格同一个词“外协按周期”。
const state = head.indexOf('完整性');
assert.deepEqual(csv.slice(1).filter(row => row[op] === data.tasks[ext].operation_ref).map(row => [row[side], row[state]]), [['原安排', '外协按周期'], ['当前试调', '外协按周期']]);
// 原安排已有外协起止时间，本用例把它移到新的试调时段。两侧都按外协周期安排，准备、加工、所需工时三格各写一次‘外协按周期’。
const TrialResults = h.module('TrialResults.jsx').default, TrialGantt = h.module('TrialGantt.jsx').default;
const prepTable = h.walk(h.render(TrialResults.Preparation, {data, name: TrialGantt.resourceNames(data), onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '工序准备需求');
const bodyRows = h.walk(prepTable).find(node => node.type === 'tbody').children;
assert.deepEqual(bodyRows[ext].children.slice(1, 4).map(cell => h.text(cell)), ['外协按周期', '外协按周期', '外协按周期']);
// 展开工时详情的需求依据：外协两侧三格都写“外协按周期”，不写 0 小时或“—”。
const detailHours = index => h.walk(bodyRows[index]).filter(node => node.type === 'details' && h.text(node) === '需求依据与数量')
  .map(node => h.text({...node, props: {...node.props, open: true}}));
for (const shown of detailHours(ext)) assert(shown.includes('准备 外协按周期 · 加工 外协按周期') && shown.includes('所需标准工时 外协按周期') && !shown.includes('0 小时'), shown);
assert.equal(detailHours(ext).length, 2);
return {merge_mode_label: true};
""", {"data": moved, "ext": ext_index})


def test_runtime_metadata_does_not_make_a_trial_geometry_change(trial_case):
    case = trial_case
    draft = create(case)
    same = change(case, draft, start="2026-09-09T08:00:00", machine="M1", operator="O1")["data"]
    assert not same["tasks"][0]["changed"] and same["operation_effort"] is None
    updated = change(case, same, key="trial-effort-change-02")["data"]
    reset = change(case, updated, start="2026-09-09T08:00:00", machine="M1", operator="O1", key="trial-effort-change-03")["data"]
    assert not reset["tasks"][0]["changed"]
    assert reset["comparison"]["changed_operations"] == 0
    assert reset["operation_effort"] is None
    before = case.conn.execute("SELECT count(*) FROM WorkbenchTrialChanges").fetchone()[0]
    no_change = change(case, reset, start="2026-09-09T08:00:00", machine="M1", operator="O1", key="trial-effort-change-04")["data"]
    assert no_change["operation_effort"] == reset["operation_effort"]
    assert case.conn.execute("SELECT count(*) FROM WorkbenchTrialChanges").fetchone()[0] == before


def test_trial_retained_requirement_keeps_original_target_separate_from_creation_execution(trial_case):
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=2,unit_hours=0.5 WHERE id=?", (case.op_id,))
    case.conn.commit()
    base = candidate(case)
    case.conn.execute("UPDATE Batches SET quantity=20 WHERE batch_id='B1'")
    case.conn.commit()
    draft = create(case, base)
    task, = draft["tasks"]
    before, after = task["operation_effort"]["before"], task["operation_effort"]["after"]
    assert before["target_quantity"] == 10 and before["execution_target_quantity"] == before["remaining_quantity"] == 10
    assert after["target_quantity"] == 10 and after["required_standard_hours"] == 7
    assert after["execution_target_quantity"] == after["remaining_quantity"] == 20
    assert after["requirement_role"] == after["allocation_state"] == "retained"
    assert after["standard"]["target_quantity"] == 10
    summary = draft["comparison"]["preparation_common"]
    assert summary["after"]["scheduled_setup_hours"]["value"] == 0
    assert summary["role_totals"]["after"]["retained"]["setup_standard_hours"]["value"] == 2
    assert summary["deltas"]["scheduled_setup_hours"]["state"] == "different_coverage"
    assert summary["deltas"]["scheduled_setup_hours"]["direction"] == "neutral"
    item, = draft["operation_effort"]["items"]
    assert item["target_quantity"] == 10 and item["execution_target_quantity"] == 20
    assert item["required_standard_hours"] == 7
    head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    origin = TrialOrigin.saved(head["admission"], rows, source)
    assert set(origin.batches) == {task["batch_ref"]} and origin.unarranged == {}
    contexts = origin.contexts(rows)
    context = contexts[task["operation_ref"]]
    original = rows[0]["original"]
    assert context["operation"] is original["operation"] and context["execution"] is original["execution"]
    assert context["batch"] is original["batch"] and context["batch_ref"] == original["batch_ref"]
    assert context["arranged"] is True
    pairs, retained = preparation_projection(
        head["admission"], saved_operation_efforts(source.document["operation_effort"]),
        saved_operation_efforts(draft["operation_effort"]), contexts=contexts,
        current_evidence={"kind": "trial", "draft_ref": draft["draft_ref"]})
    assert set(pairs) == {row["operation_ref"] for row in rows}
    assert pairs[task["operation_ref"]]["after"]["required_standard_hours"] == 7
    assert retained["role_totals"]["after"]["retained"]["setup_standard_hours"]["value"] == 2
    # 来源批次只有这一道工序且已排上：没有未安排成员，也就没有它们的问题。
    unplanned = unplanned_operations(contexts, {})
    assert unplanned == []
    apply_preparation(deepcopy(draft["tasks"]), unplanned, pairs)
    run_current_js(r"""
const TrialResults = h.module('TrialResults.jsx').default,
  TrialGantt = h.module('TrialGantt.jsx').default, TrialExport = h.module('TrialExport.js').default;
const data = sourceData;
const tree = h.render(TrialResults.Preparation, {data, name: TrialGantt.resourceNames(data), onSelect() {}}), text = h.text(tree);
assert(text.includes('保留原安排'));
const sources = h.walk(tree).filter(node => node.type === 'details' && h.text(node) === '需求依据与数量');
assert.equal(sources.length, 2);
const facts = new Map(h.walk(sources[1]).find(node => node.type === 'dl').children.filter(row => row !== null).map(row => [h.text(row.children[0]), h.text(row.children[1])]));
assert.equal(facts.get('排产目标量'), '10 · 批次目标数量');
assert.equal(facts.get('报工目标量'), '20 · 批次目标数量');
const csv = TrialExport.preparation(data).text.trim().split('\r\n').map(row => row.split(','));
const head = csv[0].map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, ''));
const current = csv[2];
assert.equal(current[head.indexOf('原需求目标量')], '10');
assert.equal(current[head.indexOf('本次执行目标量')], '20');
assert.equal(current[head.indexOf('所需标准工时（小时）')], '7');
return {shipped_contract:true, retained_quantity:true, csv_quantity:true};
""", draft)
    # A partial report leaves no completed_actuals anchor: the real execution alone makes the retained row's role.
    # The requirement itself remains 10/7h.
    case.plan(1, [case.op_id], end="2026-09-09T15:00:00")
    case.command("create", case.task(1, case.op_id), case.values(5, effective_processing_hours=2))
    started = create(case, base, key="trial-started-effort-create")
    head, rows, _source = load_draft_admission(service(case.conn).repo, started["draft_ref"])
    assert head["admission"]["execution"][rows[0]["operation_ref"]]["execution_state"] == "partial"
    assert "execution_anchor" not in rows[0]["original"]
    saved = service(case.conn).save(started["draft_ref"], {"name": "Started retained requirement"},
        started["write_context"]["write_token"], "trial-started-effort-save")["data"]
    saved_item, = saved["operation_effort"]["items"]
    assert saved_item["requirement_role"] == "execution" and saved_item["setup_state"] == "retained_in_execution"
    assert saved_item["target_quantity"] == 10 and saved_item["required_standard_hours"] == 7
    assert saved_item["execution_target_quantity"] == 20 and saved_item["remaining_quantity"] == 15


def test_trial_switches_follow_actual_type_identity_and_saved_complete_arrangements(trial_case):
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    for machine in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine,))
    case.operation(seq=2, op_type_id="T2", op_type_name="Turning")
    case.conn.commit()
    draft = create(case, candidate(case))
    common = draft["comparison"]["changeover_common"]
    assert common["before"]["count"] == common["after"]["count"] == draft["comparison"]["changeovers"] == 1
    event, = common["after"]["events"]
    assert event["previous_type"] == "Turning" and event["next_type"] == "Drilling"
    assert event["previous_type_ref"] != event["next_type_ref"]
    assert event["previous_operation_ref"] == draft["tasks"][0]["operation_ref"]
    assert event["next_operation_ref"] == draft["tasks"][1]["operation_ref"]
    # 试调两份 CSV 经真实投影写出：前后序四个时刻与完工时刻把 T 换成空格、秒按原样，重叠写“是 / 否”，次数按数写。
    run_current_js(r"""
const TrialExport = h.module('TrialExport.js').default, data = sourceData;
const switches = TrialExport.changeovers(data).text, compared = TrialExport.csv(data).text;
// 核过没有缺项写“无”：两侧汇总的缺项说明、事件的冲突格都写“无”；汇总行里属于事件的格、事件行里属于汇总的格保持空。
for (const side of ['原安排', '当前试调']) assert(switches.includes(',"' + side + '","汇总",1,1,0,0,"","","","","","","","","无","","","","","",'), switches);
assert(switches.includes(',"当前试调","切换事件","","","","","Lathe 1","Turning","Drilling","2026-09-09 08:00:00","2026-09-09 11:00:00","2026-09-09 11:00:00","2026-09-09 11:45:00","否","无",'), switches);
// 排产候选来源写候选名称，不带版本。
assert.equal(data.base_identity.kind, 'candidate');
assert(compared.includes('"' + data.base_identity.display_name + '",1,') && compared.includes('对比方案：' + data.base_identity.display_name + '；'), compared);
assert(compared.includes(',"2026-09-09 11:45:00","2026-09-09 11:45:00",') && compared.includes('；更新时间：2026-09-10 12:00:00；'), compared);
assert(!/\dT\d/.test(switches + compared), '导出时刻不写 T');
return {trial_csv_times: true};
""", draft)
    _head, rows, source = load_draft_admission(service(case.conn).repo, draft["draft_ref"])
    second = rows[1]
    slot_types = slot_operation_types(rows, source.facts.entity_refs, source.facts.tables["OpTypes"])
    assert slot_types[second["operation_ref"]] == {"ref": case.ref("op_type", "T2"), "label": "Drilling"}
    updated = change(case, draft, task=1, start="2026-09-09T12:00:00")["data"]
    assert updated["comparison"]["changeovers"] == 0
    assert updated["comparison"]["changeover_common"]["before"]["count"] == 1


def test_external_without_runtime_and_completed_retained_clear_gaps():
    """M3-4.3：外协无运行时账本时 state=not_applicable/setup_state=external/data_gaps=[]；已有效完工保留行清零过期 data_gaps。"""
    from core.services.workbench.facts.preparation_projection import project_operation_effort
    from core.services.workbench.trial.effort import _retained

    unreported = {
        "execution_state": "unreported",
        "target_basis": "batch",
        "target_quantity": 3,
        "remaining_quantity": 3,
        "confirmed_finish": None,
        "data_quality": "complete",
        "first_actual_start": None,
        "reports": [],
    }
    ext = project_operation_effort(
        None,
        None,
        allocation_state="external",
        source_available=True,
        source="external",
        execution=unreported,
        evidence_source=None,
    )
    assert ext["setup_state"] == "external"
    assert ext["state"] == "not_applicable"
    assert ext["data_gaps"] == []

    missing_ref = project_operation_effort(
        None,
        None,
        allocation_state="unknown",
        source_available=False,
        source="external",
        execution=unreported,
        evidence_source=None,
    )
    assert missing_ref["state"] == "unavailable"
    assert missing_ref["data_gaps"][0]["code"] == "reference_required"

    completed_exec = {
        **unreported,
        "execution_state": "complete",
        "remaining_quantity": 0,
        "confirmed_finish": "2026-09-09T10:00:00",
    }
    retained = _retained(
        {
            "source": "internal",
            "setup_standard_hours": 1.0,
            "setup_state": "unknown",
            "data_gaps": [{"code": "stale_gap", "message": "stale"}],
        },
        completed_exec,
    )
    assert retained["requirement_role"] == "completed"
    assert retained["setup_state"] == "already_completed"
    assert retained["data_gaps"] == []


def test_candidate_trial_labels_and_calendar_use_creation_tables(trial_case):
    """M3-3：候选生成(T0)后改设备名与班表，建试调(T1)时 DraftLabels 与 TrialOrigin.calendar_tables 均读 T1 建稿快照。"""
    from datetime import datetime

    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    for machine in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine,))
    case.operation(seq=2, op_type_id="T2", op_type_name="Drilling")
    case.conn.commit()
    base = candidate(case)

    # T0 -> T1 之间修改 M1 名称及 09-09 班次配置（插入 09:00-10:00 班间休息，使 08:00-11:45 窗口可用工时从 3.75 降为 2.75）。
    case.conn.execute("UPDATE Machines SET name='M1-Renamed-T1' WHERE machine_id='M1'")
    case.conn.commit()
    cal_service = WorkbenchCalendarService(case.conn)
    now = datetime(2026, 9, 9, 8, 0, 0)
    cal_preview = cal_service.preview(
        {
            "start_date": "2026-09-09",
            "end_date": "2026-09-09",
            "scope": "all",
            "operation": "upsert",
            "fields": {
                "periods": [
                    {"start": "08:00", "end": "09:00", "day_offset": 0},
                    {"start": "10:00", "end": "17:00", "day_offset": 0},
                ],
            },
        },
        now=now,
    )
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        cal_service.confirm(cal_preview)

    draft = create(case, base, key="trial-m3-3-t1-tables-01")
    event, = draft["comparison"]["changeover_common"]["after"]["events"]
    assert event["machine_label"] == "M1-Renamed-T1"
    m1_ref = case.ref("machine", "M1")
    m1_cap = next(item for item in draft["capacity"]["resources"] if item["resource_ref"] == m1_ref)
    assert m1_cap["available_hours"] == 2.75
