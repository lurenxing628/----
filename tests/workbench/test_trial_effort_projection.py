"""Real trial slots save requirements independently of unchanged geometry."""

import gc
import weakref
from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_trial_codec import load_object
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_policy import load_draft
from core.services.workbench.facts.trial_source_official import settles_seed_segments
from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial import adoption_validation
from core.services.workbench.trial.effort import WorkRejection, slot_hours_result, slot_operation_types
from core.services.workbench.trial.facts import trial_source_state
from core.services.workbench.trial.scenario_view import scenario_view as project_scenario
from core.services.workbench.trial.validation import TrialValidator
from tests._support.gantt_current_js import run_current_js
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.batch_support import batch_route_client, delete_batch, post, withdraw_batch
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import run_resource
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption_service
from tests.workbench.trial_adoption_support import op_ref
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import (
    batch_command,
    candidate,
    change,
    changed,
    create,
    load_verified_scenario,
    read_draft,
    read_scenario,
    service,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401


def test_new_trial_slot_persists_the_same_requirement_used_for_calendar_math(trial_case):
    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    draft = create(case)
    assert draft["operation_effort"] is None
    adjusted = changed(case, draft, start="2026-09-09T12:00:00")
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
    # 正式计划行记下了所排工种（与采用落库同一口径），原侧的工种切换次数可知：单道工序没有切换。
    assert adjusted["comparison"]["changeover_common"]["before"]["count"] == 0
    assert adjusted["comparison"]["changeover_common"]["after"]["count"] == 0
    run_current_js(r"""
const TrialResults = h.module('TrialResults.jsx').default, TrialExport = h.module('TrialExport.js').default;
const data = sourceData;
const tree = h.render(TrialResults.Preparation, {data, onSelect() {}}), text = h.text(tree);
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
    stored_effort = stored["operation_effort"]
    assert (stored_effort["operation_ref"], stored_effort["setup_standard_us"], stored_effort["processing_standard_us"],
            stored_effort["required_standard_us"]) == (task["operation_ref"], 2 * HOUR_US, 3 * HOUR_US // 2, 7 * HOUR_US // 2)
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "Saved preparation"},
                                   adjusted["write_context"]["write_token"], "trial-effort-save-01"))
    scenario = load_verified_scenario(case.conn, saved["scenario_ref"])
    reread, rows = scenario.saved, scenario.rows
    assert saved["operation_effort"] == adjusted["operation_effort"]
    assert reread["operation_effort"]["items"] == [stored_effort] and rows[0]["current"]["operation_effort"] == stored_effort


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
            total_us=None,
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
            ext_us=2 * DAY_US,
            setup_us=None,
            unit_us=None,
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
        setup_us=None,
        unit_us=None,
        ext_us=2 * DAY_US,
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
    moved = changed(
        case,
        draft,
        start="2026-09-12T11:00:00",
        machine=None,
        operator=None,
        task=ext_index,
        key="trial-ext-effort-change-01",
    )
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
const TrialResults = h.module('TrialResults.jsx').default;
const prepTable = h.walk(h.render(TrialResults.Preparation, {data, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '工序准备需求');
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
    same = changed(case, draft, start="2026-09-09T08:00:00", machine="M1", operator="O1")
    assert not same["tasks"][0]["changed"] and same["operation_effort"] is None
    updated = changed(case, same, key="trial-effort-change-02")
    reset = changed(case, updated, start="2026-09-09T08:00:00", machine="M1", operator="O1", key="trial-effort-change-03")
    assert not reset["tasks"][0]["changed"]
    assert reset["comparison"]["changed_operations"] == 0
    assert reset["operation_effort"] is None
    before = case.conn.execute("SELECT count(*) FROM WorkbenchTrialChanges").fetchone()[0]
    no_change = changed(case, reset, start="2026-09-09T08:00:00", machine="M1", operator="O1", key="trial-effort-change-04")
    assert no_change["operation_effort"] == reset["operation_effort"]
    assert case.conn.execute("SELECT count(*) FROM WorkbenchTrialChanges").fetchone()[0] == before


def test_trial_retained_requirement_keeps_original_target_separate_from_creation_execution(trial_case):
    """排产候选生成时 B1 是 10 件，之后经批次维护改成 20 件：从这个旧候选建试调，原需求仍按生成时的 10 件算（准备 2 小时
    加 10 × 0.5 小时，共 7 小时），本次执行目标量是现在的 20 件；重新打开草稿读到同样的工时。再按 20 件真实排产、正式采用并
    报工 5 件后从旧候选建试调：这道工序按执行保留，需求仍是 10 件 7 小时，执行目标 20 件、剩余 15 件。"""
    case = trial_case
    batch_command(case, "B1", quantity=10)
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000,unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    base = candidate(case)
    batch_command(case, "B1", quantity=20)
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
    assert summary["deltas"]["scheduled_setup_hours"]["value"] == -2
    item, = draft["operation_effort"]["items"]
    assert item["target_quantity"] == 10 and item["execution_target_quantity"] == 20
    assert item["required_standard_hours"] == 7
    # 来源批次只有这一道工序且已排上：没有未安排成员。按草稿存档重新打开，任务、工时明细与准备汇总都与建稿时一致。
    assert draft["unplanned_operations"] == []
    reopened = read_draft(case.conn, draft["draft_ref"])
    assert reopened["unplanned_operations"] == []
    assert reopened["tasks"][0]["operation_effort"] == task["operation_effort"]
    assert reopened["operation_effort"] == draft["operation_effort"]
    assert reopened["comparison"]["preparation_common"] == summary
    run_current_js(r"""
const TrialResults = h.module('TrialResults.jsx').default, TrialExport = h.module('TrialExport.js').default;
const data = sourceData;
const tree = h.render(TrialResults.Preparation, {data, onSelect() {}}), text = h.text(tree);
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
    # 部分报工不成为完工锚：这道工序只凭现场执行按执行保留，需求本身仍是 10 件 7 小时。
    version = _adopted_version(case, "retained-effort-at-twenty")
    reported = case.command("create", case.task(version, case.op_id), case.values(5, effective_processing_hours=2))
    assert reported["result"] == "committed", reported
    started = create(case, base, key="trial-started-effort-create")
    started_task, = started["tasks"]
    assert started_task["execution"]["execution_state"] == "partial"
    saved = written_scenario(service(case.conn), service(case.conn).save(started["draft_ref"], {"name": "Started retained requirement"},
        started["write_context"]["write_token"], "trial-started-effort-save"))
    saved_item, = saved["operation_effort"]["items"]
    assert saved_item["requirement_role"] == "execution" and saved_item["setup_state"] == "retained_in_execution"
    assert saved_item["target_quantity"] == 10 and saved_item["required_standard_hours"] == 7
    assert saved_item["execution_target_quantity"] == 20 and saved_item["remaining_quantity"] == 15


def test_trial_setup_delta_is_exact_when_the_second_operation_stays_retained(trial_case):
    """两道工序准备 1 小时与 0.275 小时：只把第一道换到别的设备，第二道仍保留原安排。新安排准备标准工时由 1.275 小时变为
    1 小时，差值按整数微秒相减、只在出口换算成小时，恰为 -0.275；页面变化列按两位小数写 -0.28。"""
    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.operation(seq=2, setup_us=HOUR_US * 11 // 40)
    case.conn.commit()
    draft = create(case, candidate(case))
    moved = changed(case, draft, start=draft["tasks"][0]["start"], machine="M2", operator="O2")
    assert [task["operation_effort"]["after"]["requirement_role"] for task in moved["tasks"]] == ["new_schedule", "retained"]
    delta = moved["comparison"]["preparation_common"]["deltas"]["scheduled_setup_hours"]
    assert (delta["reference_value"], delta["selected_value"], delta["value"]) == (1.275, 1.0, -0.275)
    assert delta["state"] == "different_coverage"
    shown = run_current_js(r"""
const TrialResults = h.module('TrialResults.jsx').default;
const table = h.walk(h.render(TrialResults.Preparation, {data: sourceData, onSelect() {}})).find(node => node.type === 'table' && node.props['aria-label'] === '准备需求汇总');
const row = h.walk(table).find(node => node.type === 'tbody').children.find(item => h.text(item.children[0]) === '新安排准备标准工时');
return {change: h.text(row.children[3])};
""", moved)["result"]
    assert shown["change"] == "-0.28" + delta["reason"]["message"]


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
    repo = service(case.conn).repo
    full_header = {**repo.draft_scalar_header(draft["draft_ref"]), **repo.draft_archives(draft["draft_ref"])}
    _head, rows, source = load_draft(repo, full_header, names=False)
    second = rows[1]
    slot_types = slot_operation_types(rows, source.facts.entity_refs, source.facts.tables["OpTypes"])
    assert slot_types[second["operation_ref"]] == {"ref": case.ref("op_type", "T2"), "label": "Drilling"}
    updated = changed(case, draft, task=1, start="2026-09-09T12:00:00")
    assert updated["comparison"]["changeovers"] == 0
    assert updated["comparison"]["changeover_common"]["before"]["count"] == 1


def test_external_without_runtime_and_completed_retained_have_no_gaps(trial_case):
    """M3-4.3：外协无运行时账本时 state=not_applicable/setup_state=external/data_gaps=[]；有完整工时分解的工序经真实报工
    完工->建稿记完工且没有缺项，撤销报工后回到保留。"""
    from core.services.workbench.facts.preparation_projection import project_operation_effort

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

    case = trial_case
    v1 = _adopted_version(case, "m3-4-3-real-complete-v1", "B1", start_date="2026-09-09")
    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
        ),
    )
    assert rep["result"] == "committed", rep
    report = rep["data"]["rows"][0]
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="m3-4-3-real-complete-draft")
    item, = draft["operation_effort"]["items"]
    assert item["requirement_role"] == "completed"
    assert item["setup_state"] == "already_completed"
    assert item["data_gaps"] == []
    assert item["remaining_quantity"] == 0

    voided = case.command(
        "report_void",
        report["report_ref"],
        {"original_revision_ref": report["revision_ref"], "reason": "误报撤销", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided
    reread = read_draft(case.conn, draft["draft_ref"])
    reverted, = reread["operation_effort"]["items"]
    assert reverted["requirement_role"] == "retained"
    assert reverted["setup_state"] == "pending"
    assert reverted["remaining_quantity"] == 3


def test_candidate_trial_labels_and_calendar_use_creation_tables(trial_case):
    """M3-3：候选生成(T0)后改设备名与班表，建试调(T1)时 TrialLabels 与 TrialOrigin.calendar_tables 均读 T1 建稿快照。"""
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
    changes, _stamp = cal_service.prepare_range_confirm(cal_preview)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        cal_service.write_range(changes)

    draft = create(case, base, key="trial-m3-3-t1-tables-01")
    event, = draft["comparison"]["changeover_common"]["after"]["events"]
    assert event["machine_label"] == "M1-Renamed-T1"
    # 原安排侧是候选自己的安排，设备名取候选运行归档里的名称，不取建稿时改过的名称；导出的切换明细同样如此。
    original, = draft["comparison"]["changeover_common"]["before"]["events"]
    assert original["machine_label"] == "Lathe 1"
    assert _exported_changeover_machines(draft) == [("原安排", "Lathe 1"), ("当前试调", "M1-Renamed-T1")]
    m1_ref = case.ref("machine", "M1")
    m1_cap = next(item for item in draft["capacity"]["resources"] if item["resource_ref"] == m1_ref)
    assert m1_cap["available_hours"] == 2.75


def _exported_changeover_machines(data):
    """The (side, machine name) of every switch event row the trial's exported changeovers (``TrialExport.changeovers``)
    write, in order."""
    return [tuple(row) for row in run_current_js(r"""
const TrialExport = h.module('TrialExport.js').default;
const rows = TrialExport.changeovers(sourceData).text.trim().split('\r\n')
  .map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const head = rows[0], side = head.indexOf('安排侧'), kind = head.indexOf('记录类型'), machine = head.indexOf('设备');
return rows.slice(1).filter(row => row[kind] === '切换事件').map(row => [row[side], row[machine]]);
""", data)["result"]]



def test_new_slot_names_follow_the_draft_read_and_the_save(trial_case):
    """R11-A5：建稿后经资源维护新增设备 M4 / New lathe 并授权 O1，把两道不同工种的工序都改派到 M4。新排槽的设备名与
    工种名按读取时点取：草稿按本次读到的现场资源（事件与导出都是 New lathe），普通保存锁定保存时的资源，重开读同一份；
    工种 Drilling 改名后草稿显示新名，保存后再改设备名与工种名，重开仍是保存时的名称，草稿则跟着现场走。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.operation(seq=2, op_type_id="T2", op_type_name="Drilling")
    case.conn.commit()
    draft = create(case, candidate(case), key="r11-a5-new-slot-create")
    m4 = run_resource(case.conn, "machine", "create", {
        "business_code": "M4", "label": "New lathe", "fields": {},
        "relationships": {"op_type_refs": [case.ref("op_type", "T1"), case.ref("op_type", "T2")]},
    })["data"]["entity_ref"]
    permissions = WorkbenchOperatorMachinePermissions(case.conn)
    preview = permissions.preview(case.ref("operator", "O1"), [
        {"machine_ref": case.ref("machine", "M1"), "skill_level": "normal", "is_primary": "yes"},
        {"machine_ref": m4, "skill_level": "normal", "is_primary": "no"},
    ])
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        permissions.confirm(preview)
    draft = changed(case, draft, task=0, machine="M4", operator="O1", start="2026-09-09T08:00:00",
                    key="r11-a5-move-first-01")
    draft = changed(case, draft, task=1, machine="M4", operator="O1", start="2026-09-09T11:00:00",
                    key="r11-a5-move-second-1")

    def switch(data):
        event, = data["comparison"]["changeover_common"]["after"]["events"]
        return event["machine_ref"], event["machine_label"], event["previous_type"], event["next_type"]

    assert switch(draft) == (m4, "New lathe", "Turning", "Drilling")
    assert _exported_changeover_machines(draft) == [("原安排", "Lathe 1"), ("当前试调", "New lathe")]
    run_resource(case.conn, "op_type", "update", {"label": "Drilling revised"}, code="T2")
    draft = read_draft(case.conn, draft["draft_ref"])
    assert switch(draft) == (m4, "New lathe", "Turning", "Drilling revised")
    saved = written_scenario(service(case.conn), service(case.conn).save(draft["draft_ref"], {"name": "R11 A5 new slot names"},
                                    draft["write_context"]["write_token"], "r11-a5-new-slot-save"))
    assert switch(saved) == switch(read_scenario(case.conn, saved["scenario_ref"])) == (
        m4, "New lathe", "Turning", "Drilling revised")
    run_resource(case.conn, "machine", "update", {"label": "New lathe later"}, code="M4")
    run_resource(case.conn, "op_type", "update", {"label": "Drilling later"}, code="T2")
    assert switch(read_scenario(case.conn, saved["scenario_ref"])) == (m4, "New lathe", "Turning", "Drilling revised")
    assert switch(read_draft(case.conn, draft["draft_ref"])) == (m4, "New lathe later", "Turning", "Drilling later")


def _report_on_m1(case, version, op_id, start, end):
    reported = case.command("create", case.task(version, op_id), case.values(
        3, actual_start=start, actual_end=end, effective_processing_hours=1))
    assert reported["result"] == "committed", reported


def _adopted_version(case, key, *batch_ids, start_date="2026-09-09"):
    """One real run of ``batch_ids`` (B1 by default) from ``start_date`` adopted as the new official version."""
    accepted = case.accept(key=key + "-run", settings=case.settings(*batch_ids, start_date=start_date))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    candidate_ref = result["candidates"][0]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    preview = adopter.preview(candidate_ref)
    assert preview["validation"]["can_adopt"] is True, preview["validation"]
    adopted = adopter.adopt(candidate_ref, preview["write_context"]["write_token"], key + "-adopt", INTENT)
    return adopted["data"]["official_plan"]["version"]


def test_official_trial_original_side_shows_the_machine_names_its_version_recorded(trial_case):
    """正式计划来源：v2 采用时 B1 第 1、2 道已在 M1 报完、作为执行种子冻结分段（分段记下发布时的设备名），第 3 道是计划行
    （排程行记下发布的设备名）。建稿前把 M1 改名：原安排侧的两次切换（后一段分别是第 2 道的冻结分段与第 3 道的计划行）都显示
    本版本记下的名称，当前试调侧显示建稿准入时的新名称。导出的切换明细同样如此。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    second = case.operation(seq=2, op_type_id="T2", op_type_name="Drilling")
    third = case.operation(seq=3)
    case.conn.commit()
    v1 = _adopted_version(case, "published-names-v1")
    _report_on_m1(case, v1, case.op_id, "2026-09-09T08:00:00", "2026-09-09T09:00:00")
    _report_on_m1(case, v1, second, "2026-09-09T09:00:00", "2026-09-09T10:00:00")

    v2 = _adopted_version(case, "published-names-v2")
    assert {row[0] for row in case.conn.execute(
        "SELECT basis_kind FROM Schedule WHERE version=? AND op_id IN (?,?)", (v2, case.op_id, second))} == {"execution_seed"}
    case.conn.execute("UPDATE Machines SET name='Lathe 1 at draft' WHERE machine_id='M1'")
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="published-names-create")
    refs = {op_id: case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                     (str(op_id),)).fetchone()[0] for op_id in (case.op_id, second, third)}
    common = draft["comparison"]["changeover_common"]
    for side, names in (("before", ("Lathe 1",) * 2), ("after", ("Lathe 1 at draft",) * 2)):
        assert [(event["previous_operation_ref"], event["next_operation_ref"], event["machine_label"])
                for event in common[side]["events"]] == [
            (refs[case.op_id], refs[second], names[0]), (refs[second], refs[third], names[1])], side
    assert _exported_changeover_machines(draft) == [
        ("原安排", "Lathe 1"), ("原安排", "Lathe 1"), ("当前试调", "Lathe 1 at draft"), ("当前试调", "Lathe 1 at draft")]


def test_official_trial_original_side_reads_the_frozen_segments_of_an_older_version(trial_case, monkeypatch):
    """正式计划来源比当前正式计划旧：B1 第 1 道 3 件、每件 1 小时，另三道背景工序各 3 件、每件 1/3 小时。真实采用 v1 后，
    B1 第 1 道分三段报完（9/9 08–09 在 M1/O1、09–10 在 M2/O2、10–11 在 M1/O1）；采用 v2 时这三段作为执行种子冻结。之后
    经资源维护把两台设备改名，再采用 v3。从 v2 建试调：行问题为空；原安排侧的换型读 v2 自己冻结的分段与排程行（发布时的
    名称），当前试调侧读建稿准入的名称；当前侧容量按三段实绩与各道预约计，M1/O1 各 4 小时、M2/O2 各 2 小时，没有重叠。
    这份旧版要用的标签与甘特图原文都在读快照里取出：退出读快照后草稿的校验与投影、方案的投影与采用核对都不再执行 SQL。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    for machine in ("M1", "M2"):
        case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T2')", (machine,))
    drilling = dict(op_type_id="T2", op_type_name="Drilling", unit_us=HOUR_US // 3)
    second = case.operation(seq=2, machine_id="M2", operator_id="O2", **drilling)
    third = case.operation(seq=3, **drilling)
    case.batch("B2")
    before = case.operation("B2", **drilling)
    case.conn.commit()
    v1 = _adopted_version(case, "older-frozen-segments-v1", "B1", "B2", start_date="2026-09-08")
    for hour, machine, operator in ((8, "M1", "O1"), (9, "M2", "O2"), (10, "M1", "O1")):
        reported = case.command("create", case.task(v1, case.op_id), case.values(
            1, actual_start=f"2026-09-09T{hour:02d}:00:00", actual_end=f"2026-09-09T{hour + 1:02d}:00:00",
            effective_processing_hours=1, actual_machine_ref=case.ref("machine", machine),
            actual_operator_ref=case.ref("operator", operator)))
        assert reported["result"] == "committed", reported
    v2 = _adopted_version(case, "older-frozen-segments-v2", "B1", "B2", start_date="2026-09-08")
    for code, label in (("M1", "Lathe 1 renamed"), ("M2", "Lathe 2 renamed")):
        run_resource(case.conn, "machine", "update", {"label": label}, code=code)
    _adopted_version(case, "older-frozen-segments-v3", "B1", "B2", start_date="2026-09-08")

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="older-frozen-segments-create")
    assert draft["validation"]["issues"] == []
    refs = {op_id: case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                     (str(op_id),)).fetchone()[0] for op_id in (case.op_id, second, third, before)}
    m1, m2 = case.ref("machine", "M1"), case.ref("machine", "M2")
    common = draft["comparison"]["changeover_common"]

    def events(side):
        return sorted((event["machine_ref"], event["previous_operation_ref"], event["next_operation_ref"],
                       event["previous_start"], event["next_segment_index"], event["machine_label"])
                      for event in common[side]["events"])

    for side, suffix in (("before", ""), ("after", " renamed")):
        assert events(side) == sorted([
            (m1, refs[before], refs[case.op_id], "2026-09-08T11:00:00", 0, "Lathe 1" + suffix),
            (m1, refs[case.op_id], refs[third], "2026-09-09T10:00:00", None, "Lathe 1" + suffix),
            (m2, refs[case.op_id], refs[second], "2026-09-09T09:00:00", None, "Lathe 2" + suffix),
        ]), side
    hours = {item["resource_ref"]: (item["occupied_hours"], item["overlap_hours"])
             for item in draft["capacity"]["resources"]}
    assert hours == {m1: (4, 0), case.ref("operator", "O1"): (4, 0), m2: (2, 0), case.ref("operator", "O2"): (2, 0)}

    def no_sql(compute):
        statements = []
        case.conn.set_trace_callback(statements.append)
        try:
            return compute()
        finally:
            case.conn.set_trace_callback(None)
            assert statements == [], statements

    trial = service(case.conn)
    with candidate_read_snapshot(case.conn):
        header = trial.require_draft_header(draft["draft_ref"])
        loaded = trial.load_draft(draft["draft_ref"], header=header, source_state=trial_source_state(case.conn))
    # 走旧正式版分支：来源是 v2，建稿准入记下的正式基准是 v3；草稿行里 B1 第 1 道是要读 v2 冻结分段的本厂正时长执行种子。
    admission = loaded.head["admission"]
    assert admission["source"]["identity"]["version"] == v2 != admission["baseline"]["version"]
    assert [row["operation_ref"] for row in loaded.rows if settles_seed_segments(row["original"])] == [refs[case.op_id]]
    reread = no_sql(lambda: trial.draft(loaded))
    assert reread["comparison"]["changeover_common"] == common and reread["capacity"] == draft["capacity"]

    saved = trial.save(draft["draft_ref"], {"name": "Older version"}, draft["write_context"]["write_token"],
                       "older-frozen-segments-save")["data"]
    with candidate_read_snapshot(case.conn):
        loaded_scenario = trial.load_scenario(header=trial.require_scenario_scalar_header(saved["scenario_ref"]))
    scenario = no_sql(lambda: project_scenario(loaded_scenario))
    assert scenario["comparison"]["changeover_common"]["before"] == common["before"]

    checked = []
    real_check = adoption_validation._check_trial_adoption
    monkeypatch.setattr(adoption_validation, "_check_trial_adoption",
                        lambda *args: checked.append(args) or no_sql(lambda: real_check(*args)))
    checked_preview = trial_adoption_service(case.conn).preview(saved["scenario_ref"])
    assert len(checked) == 1
    assert checked_preview["validation"] == {"status": "valid", "can_adopt": True, "issues": []}


def test_wip_continuation_effort_excludes_full_order_standard_and_graph_uses_tail_duration(trial_case):
    """Cluster 6 续占工时账：原单 3 件×0.25h（全单定额 0.75h），报 1 件后 09:00-16:00 按 ETA 续占（尾段 7h）；
    续占记 RETAINED/retained_in_execution、slot_quantity 与本次标准工时均为 None，不混入本次需求，全单定额独立展示，
    交给求解的硬底种子按续占尾段占机。"""
    from contextlib import nullcontext
    from datetime import datetime

    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.facts.candidate_effort import candidate_operation_effort_projection
    from core.services.workbench.facts.candidate_read_source import read_candidate_source
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.facts.preparation_projection import preparation_summary
    from core.services.workbench.run.input_effort import prepare_result_efforts
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_compute_support import prepare_run_input

    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=900000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "wip-cont-effort-v1", "B1", start_date="2026-09-10")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    now = datetime(2026, 9, 10, 12, 0)
    est = WorkbenchExecutionProgressService(case.conn, clock=lambda: now).set_finish_estimate(
        op_ref,
        {"estimated_finish_at": "2026-09-10T16:00:00", "declared_operator": "班长"},
        request_key="wip-cont-effort-eta-01",
    )
    assert est["result"] == "committed", est

    settings = case.settings("B1", start_date="2026-09-10", end_date="2026-09-20")
    business = prepare_run_input(
        case.conn, settings, case.projections("B1", start_date="2026-09-10"), evaluated_at=now
    )
    effort = next(item for item in prepare_result_efforts(business, fill_sets=()).base if item.op_id == case.op_id)
    assert effort.requirement_role == "retained"
    assert effort.setup_state == "retained_in_execution"
    assert effort.slot_quantity is None
    assert effort.setup_standard_us is None
    assert effort.processing_standard_us is None
    assert effort.required_standard_us is None
    assert effort.data_gaps == ()

    # 续占交给求解的是它的硬底种子：从末段报工结束 09:00 连续占机到预计完工 16:00（7 小时），不另报工时。
    seed = next(item for item in business.seeds.seed_results if item["op_id"] == case.op_id)
    assert (seed["seed_source"], seed["end_time"] - seed["start_time"]) == ("wip_continuation", timedelta(hours=7))

    accepted = case.accept(key="wip-cont-effort-run-01", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = read_candidate_source(store, cand_ref)
        projected = candidate_operation_effort_projection(source)
    row = projected[op_ref]
    assert row["requirement_role"] == "retained"
    assert row["setup_state"] == "retained_in_execution"
    assert row["state"] == "retained_continuation"
    assert row["required_standard_us"] is None
    assert row["data_gaps"] == []
    assert row["standard"]["standard_total_us"] == 3 * HOUR_US // 4
    from core.services.workbench.run.decision_preparation_export import _effort_cell

    assert _effort_cell(row, "state") == "按预计完工续占，本次不计标准工时"
    summary = preparation_summary([dict(row, operation_ref=op_ref, arranged=True)])
    assert summary["metrics"]["pending_processing_hours"]["value"] == 0
    assert summary["metrics"]["scheduled_processing_hours"]["value"] == 0
    assert summary["role_totals"]["retained"]["count"] == 1
    assert summary["role_totals"]["retained"]["required_standard_hours"]["unknown_count"] == 0
    assert summary["role_totals"]["retained"]["required_standard_hours"]["reason"] is None

    # 试调当前侧（从 v1 报工设 ETA 后直接建稿）同源生成 continuation_operation_effort，且容量窗涵盖历史段 + 续占尾段共 8 小时。
    draft_from_v1 = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="wip-cont-effort-trial-v1")
    task_v1, = draft_from_v1["tasks"]
    assert task_v1["operation_effort"]["before"]["required_standard_hours"] == pytest.approx(0.75)
    after_v1 = task_v1["operation_effort"]["after"]
    assert after_v1["requirement_role"] == "retained"
    assert after_v1["setup_state"] == "retained_in_execution"
    assert after_v1["state"] == "retained_continuation"
    assert after_v1["required_standard_hours"] is None
    assert after_v1["data_gaps"] == []
    assert after_v1["standard"]["standard_total_hours"] == pytest.approx(0.75)
    prep_after = draft_from_v1["comparison"]["preparation_common"]["role_totals"]["after"]["retained"]
    assert prep_after["count"] == 1
    assert prep_after["required_standard_hours"]["unknown_count"] == 0
    assert prep_after["required_standard_hours"]["reason"] is None
    assert draft_from_v1["time_scope"]["start"] == "2026-09-10T08:00:00"
    assert draft_from_v1["time_scope"]["end"] == "2026-09-10T16:00:00"
    assert draft_from_v1["capacity"]["start"] == "2026-09-10T08:00:00"
    assert draft_from_v1["capacity"]["end"] == "2026-09-10T16:00:00"
    cap_by_ref = {item["resource_ref"]: item["occupied_hours"] for item in draft_from_v1["capacity"]["resources"]}
    assert cap_by_ref[case.ref("machine", "M1")] == pytest.approx(8.0)
    assert cap_by_ref[case.ref("operator", "O1")] == pytest.approx(8.0)


def test_trial_paused_remainder_effort_and_previous_day_history_capacity_bounds(trial_case, monkeypatch):
    """暂停余段在拖动、移回原位与保存重开时均按当前剩余件数建账（slot_quantity == remaining_quantity == 2）；
    前一日历史实绩段拉宽展示/容量窗，但不推移 adoption_input 使用的 current_bounds 起算日。"""
    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.trial import validation as trial_validation
    from tests.workbench.trial_support import read_scenario

    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "paused-effort-v1", "B1", start_date="2026-09-10")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    # 前一日 2026-09-09 15:00-16:00 报工 1 件，次日 2026-09-10 08:00 登记暂停让机（剩余 2 件）。
    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T15:00:00",
            actual_end="2026-09-09T16:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    pause_svc = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 8, 0))
    paused = pause_svc.register_pause(
        op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="paused-effort-pause-01"
    )
    assert paused["result"] == "committed", paused

    captured_bounds = []
    orig_adoption_input = trial_validation.adoption_input

    def spy_adoption_input(origin, *, current_bounds):
        captured_bounds.append(current_bounds)
        return orig_adoption_input(origin, current_bounds=current_bounds)

    monkeypatch.setattr(trial_validation, "adoption_input", spy_adoption_input)
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="paused-effort-trial-create")
    # 1. 未拖动原稿即按剩余 2 件生成 new_schedule 账，原侧保留 3 件 3 小时。
    item, = draft["operation_effort"]["items"]
    assert item["requirement_role"] == "new_schedule"
    assert item["slot_quantity"] == 2
    assert item["remaining_quantity"] == 2
    assert item["required_standard_hours"] == pytest.approx(2.0)
    assert draft["tasks"][0]["operation_effort"]["before"]["required_standard_hours"] == pytest.approx(3.0)
    # 2. 展示与容量窗覆盖前一日历史实绩段 09-09 15:00，但 adoption_input 的 current_bounds 仍从 09-10 起算！
    assert draft["capacity"]["start"] == "2026-09-09T15:00:00"
    assert draft["time_scope"]["start"] == "2026-09-09T15:00:00"
    assert captured_bounds and all(bound[0].date().isoformat() == "2026-09-10" for bound in captured_bounds)

    # 3. 拖动剩余 2 件至 13:00-15:00，保存并重开：slot_quantity == 2 且 remaining_quantity == 2。
    moved = changed(
        case, draft, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="paused-effort-drag-01"
    )
    moved_item, = moved["operation_effort"]["items"]
    assert moved_item["slot_quantity"] == 2
    assert moved_item["remaining_quantity"] == 2
    assert moved_item["required_standard_hours"] == pytest.approx(2.0)
    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved["draft_ref"],
        {"name": "Paused 2pcs scenario"},
        moved["write_context"]["write_token"],
        "paused-effort-save-01",
    ))
    saved_item, = saved["operation_effort"]["items"]
    assert saved_item["slot_quantity"] == 2 and saved_item["remaining_quantity"] == 2
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    reopened_item, = reopened["operation_effort"]["items"]
    assert reopened_item["slot_quantity"] == 2 and reopened_item["remaining_quantity"] == 2

    # 4. 拖回原时段起点的场景（基于已排 2 件余段的草稿拖走再拖回原位）：仍按剩余 2 件计账。
    draft_v2 = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="paused-effort-trial-reset")
    dragged = changed(
        case, draft_v2, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="paused-effort-drag-02"
    )
    returned = changed(
        case, dragged, start="2026-09-10T08:00:00", machine="M1", operator="O1", key="paused-effort-drag-03"
    )
    returned_item, = returned["operation_effort"]["items"]
    assert returned_item["requirement_role"] == "new_schedule"
    assert returned_item["slot_quantity"] == 2
    assert returned_item["remaining_quantity"] == 2
    assert returned_item["required_standard_hours"] == pytest.approx(2.0)


def test_r2_a03_cancelled_pause_keeps_moved_slot_hours_consistent_across_get_save_and_replay(trial_case):
    """R2-A03：3 件单件 1h，报 1 件后暂停并把余下 2 件移入新槽位，随后现场取消暂停；
    草稿 GET 与保存后 GET /scenarios/<ref> 两处的 hours.total_hours 全为 2.0，slot_quantity == 2，POST /save 幂等重放
    读回首发回执原样。取消暂停后预计完工（11:00）已过又没有有效续占尾段，是未证在制：两处都只报 wip_eta_expired，
    不按标准工时误报 calendar_duration_conflict，容量只占已证实的 08:00-09:00 历史实占，不伪造 13:00-15:00 的预约段。"""
    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.trial_support import BASE, NOW, api
    from web.runtime_host import install_wall_clock

    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "r2-a03-cancel-pause-v1", "B1", start_date="2026-09-10")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 30))
    paused = progress.register_pause(
        op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="r2-a03-cancel-pause-01"
    )
    assert paused["result"] == "committed", paused
    pause_ref = paused["data"]["pause_ref"]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r2-a03-trial-create-01")
    moved = changed(
        case, draft, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="r2-a03-trial-drag-01"
    )
    assert moved["tasks"][0]["hours"]["total_hours"] == pytest.approx(2.0)

    cancelled = progress.cancel_pause(op_ref, {"pause_ref": pause_ref}, request_key="r2-a03-cancel-pause-02")
    assert cancelled["result"] == "committed", cancelled

    install_wall_clock(case.app, lambda: NOW)
    client = api(case)
    draft_ref = moved["draft_ref"]
    draft_get = client.get(f"{BASE}/drafts/{draft_ref}")
    assert draft_get.status_code == 200, draft_get.get_json()
    draft_data = draft_get.get_json()["data"]

    save_payload = {
        "write_token": draft_data["write_context"]["write_token"],
        "request_key": "r2-a03-trial-save-01",
        "input": {"name": "R2-A03 取消暂停方案"},
    }
    first_save = client.post(f"{BASE}/drafts/{draft_ref}/save", json=save_payload)
    assert first_save.status_code == 200, first_save.get_json()
    saved_data = first_save.get_json()["data"]

    scenario_get = client.get(f"{BASE}/scenarios/{saved_data['scenario_ref']}")
    assert scenario_get.status_code == 200, scenario_get.get_json()
    scenario_data = scenario_get.get_json()["data"]

    replay_save = client.post(f"{BASE}/drafts/{draft_ref}/save", json={**save_payload, "write_token": "expired"})
    assert replay_save.status_code == 200, replay_save.get_json()
    assert replay_save.get_json()["replayed"] is True
    replay_data = replay_save.get_json()["data"]

    assert replay_data == saved_data
    for label, view in (("draft_get", draft_data), ("scenario_get", scenario_data)):
        task, = view["tasks"]
        effort_item, = view["operation_effort"]["items"]
        assert task["hours"]["total_hours"] == pytest.approx(2.0), (label, task["hours"])
        assert effort_item["slot_quantity"] == 2, (label, effort_item)
        assert task["operation_effort"]["after"]["required_standard_hours"] == pytest.approx(2.0), (
            label, task["operation_effort"]["after"],
        )
        issue_codes = {item["code"] for item in view["validation"]["issues"]}
        assert "wip_eta_expired" in issue_codes, (label, view["validation"]["issues"])
        assert "calendar_duration_conflict" not in issue_codes, (label, view["validation"]["issues"])
        # R3-03：取消暂停后两处容量均保留 08:00-09:00 的 1h 历史实占，time_scope.start 含 08:00。
        assert view["time_scope"]["start"] == "2026-09-10T08:00:00", (label, view["time_scope"])
        assert view["capacity"]["start"] == "2026-09-10T08:00:00", (label, view["capacity"])
        cap_by_ref = {item["resource_ref"]: item for item in view["capacity"]["resources"]}
        for kind, code in (("machine", "M1"), ("operator", "O1")):
            res = cap_by_ref[case.ref(kind, code)]
            assert res["occupied_hours"] == pytest.approx(1.0), (label, kind, res)
            assert res["arranged_hours"] == pytest.approx(1.0), (label, kind, res)
            assert res["segments"] == [
                {"start": "2026-09-10T08:00:00", "end": "2026-09-10T09:00:00", "concurrent_operations": 1},
            ], (label, kind, res)


def test_r3_03_cancelled_pause_history_segment_visible_to_changeover_across_lifecycle(trial_case):
    """R3-03：同机 M1 上 B1（Turning）在 08:00-09:00 报工 1 件并暂停、余段移至 13:00-15:00，B2（Drilling）排在 11:00-12:00；
    现场取消暂停后，草稿 GET 与方案重开两处不仅保留 08:00-09:00 历史实占，且换型前序均可见该历史段；保存原键重放读回首发回执原样。
    B1 预计完工（11:00）已过又没有有效续占尾段，是未证在制：只占已证实的历史段，不再占 13:00-15:00 的旧预约。"""
    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.trial_support import BASE, NOW, api
    from web.runtime_host import install_wall_clock

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    op_b2 = case.operation(
        "B2", seq=1, op_type_id="T2", op_type_name="Drilling",
        machine_id="M1", operator_id="O2", setup_us=0, unit_us=HOUR_US,
    )
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T11:00:00"},
            {"op_id": op_b2, "machine_id": "M1", "operator_id": "O2",
             "start_time": "2026-09-10T11:00:00", "end_time": "2026-09-10T12:00:00"},
        ],
    )
    case.conn.commit()
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]

    assert case.command(
        "create",
        case.task(1, case.op_id),
        case.values(
            1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )["result"] == "committed"
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 30))
    pause_ref = progress.register_pause(
        op1_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="r3-03-chg-pause-01"
    )["data"]["pause_ref"]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r3-03-chg-create-01")
    b1_index = next(i for i, row in enumerate(draft["tasks"]) if row["batch_id"] == "B1")
    moved = changed(
        case, draft, task=b1_index, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="r3-03-chg-drag-01"
    )
    assert progress.cancel_pause(op1_ref, {"pause_ref": pause_ref}, request_key="r3-03-chg-cancel-01")["result"] == "committed"

    install_wall_clock(case.app, lambda: NOW)
    client = api(case)
    draft_ref = moved["draft_ref"]
    draft_data = client.get(f"{BASE}/drafts/{draft_ref}").get_json()["data"]
    save_payload = {
        "write_token": draft_data["write_context"]["write_token"],
        "request_key": "r3-03-chg-save-01",
        "input": {"name": "R3-03 取消暂停换型方案"},
    }
    saved_data = client.post(f"{BASE}/drafts/{draft_ref}/save", json=save_payload).get_json()["data"]
    scenario_data = client.get(f"{BASE}/scenarios/{saved_data['scenario_ref']}").get_json()["data"]
    replay_resp = client.post(f"{BASE}/drafts/{draft_ref}/save", json={**save_payload, "write_token": "expired"})
    assert replay_resp.status_code == 200 and replay_resp.get_json()["replayed"] is True
    replay_data = replay_resp.get_json()["data"]

    assert replay_data == saved_data
    for label, view in (("draft_get", draft_data), ("scenario_get", scenario_data)):
        assert view["time_scope"]["start"] == "2026-09-10T08:00:00", label
        cap_by_ref = {item["resource_ref"]: item["occupied_hours"] for item in view["capacity"]["resources"]}
        assert cap_by_ref[case.ref("machine", "M1")] == pytest.approx(2.0), (label, cap_by_ref)
        assert cap_by_ref[case.ref("operator", "O1")] == pytest.approx(1.0), (label, cap_by_ref)
        events = view["comparison"]["changeover_common"]["after"]["events"]
        history_events = [
            ev for ev in events
            if ev["previous_operation_ref"] == op1_ref
            and ev["next_operation_ref"] == op2_ref
            and ev["previous_start"] == "2026-09-10T08:00:00"
            and ev["previous_end"] == "2026-09-10T09:00:00"
        ]
        assert len(history_events) == 1, (label, events)
        assert history_events[0]["previous_segment_index"] == 0
        assert (history_events[0]["previous_type"], history_events[0]["next_type"]) == ("Turning", "Drilling")


def test_r3_06_live_report_updates_after_remaining_quantity_across_lifecycle_and_history(trial_case):
    """R3-06：3 件草稿（含已排 B1、无槽仍有效参与的待料 B2、已排未报工 B3）建稿后对 B1、B2 各报工 1 件；
    草稿读取、改稿、普通保存、方案重开与历史准备投影中 B1 与 B2 的 operation_effort.after.remaining_quantity
    均为 2（不回退为建稿旧值 3），来源侧 before 仍保留 3。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
    from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
    from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
    from core.services.workbench.trial.preparation import after_preparation_rows, saved_scenario_execution
    from tests.workbench.trial_support import read_scenario

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", quantity=3)
    case.operation("B3", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    v1 = _adopted_version(case, "r3-06-live-prep-v1", "B1", "B2", "B3", start_date="2026-09-09")

    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    b2_batch_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b2_batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_batch_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"),
                      "required_quantity": 3, "available_quantity": 0, "operation_ref": b2_ref, "arrivals": []}],
        }))
    stage_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r3-06-stage-run-01", settings=case.settings("B1", "B2", "B3", start_date="2026-09-09", material_strategy="stage"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    cand_ref = stage_run["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r3-06-trial-create")
    assert {task["batch_id"] for task in draft["tasks"]} == {"B1", "B3"}
    assert [u["operation_ref"] for u in draft["unplanned_operations"]] == [b2_ref]

    # 建稿后对已排 B1 与无槽有效 B2 各报工 1 件。
    for op_id, mid, oid in ((case.op_id, "M1", "O1"), (op_b2, "M2", "O2")):
        rep = case.command(
            "create",
            case.task(v1, op_id),
            case.values(
                1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
                effective_processing_hours=1.0, actual_machine_ref=case.ref("machine", mid),
                actual_operator_ref=case.ref("operator", oid),
            ),
        )
        assert rep["result"] == "committed", rep

    reread_draft = read_draft(case.conn, draft["draft_ref"])
    b3_index = next(i for i, row in enumerate(reread_draft["tasks"]) if row["batch_id"] == "B3")
    moved_draft = changed(
        case, reread_draft, task=b3_index, start="2026-09-10T08:00:00", machine="M3", operator="O3", key="r3-06-change-b3-01"
    )
    saved = written_scenario(service(case.conn), service(case.conn).save(
        moved_draft["draft_ref"], {"name": "R3-06 live prep"}, moved_draft["write_context"]["write_token"], "r3-06-save-000001"
    ))
    reopened = read_scenario(case.conn, saved["scenario_ref"])
    assert "unplanned_execution" not in saved and "freeze_policy" not in saved
    assert "unplanned_execution" not in reopened and "freeze_policy" not in reopened

    for label, view in (
        ("draft_get", reread_draft),
        ("change", moved_draft),
        ("scenario_get", saved),
    ):
        b1_task = next(row for row in view["tasks"] if row["operation_ref"] == b1_ref)
        b2_unplanned = next(row for row in view["unplanned_operations"] if row["operation_ref"] == b2_ref)
        assert b1_task["operation_effort"]["before"]["remaining_quantity"] == 3, (label, b1_task["operation_effort"])
        assert b1_task["operation_effort"]["after"]["remaining_quantity"] == 2, (label, b1_task["operation_effort"])
        assert b2_unplanned["operation_effort"]["before"]["remaining_quantity"] == 3, (label, b2_unplanned["operation_effort"])
        assert b2_unplanned["operation_effort"]["after"]["remaining_quantity"] == 2, (label, b2_unplanned["operation_effort"])

    # 历史准备投影（与 history/metrics.py:_trial_preparation 同一契约）同样按保存时执行事实产出 remaining_quantity == 2。
    verified = load_verified_scenario(case.conn, saved["scenario_ref"])
    _, _, effective_refs = saved_effective_members(verified.saved, verified.rows, verified.origin)
    saved_exec = saved_scenario_execution(verified.saved, verified.rows)
    hist_rows = after_preparation_rows(
        saved_operation_efforts(verified.saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
        current_execution=saved_exec,
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=verified.origin.contexts(verified.rows),
        effective_refs=effective_refs,
    )
    by_ref = {row["operation_ref"]: row for row in hist_rows}
    assert by_ref[b1_ref]["remaining_quantity"] == 2
    assert by_ref[b2_ref]["remaining_quantity"] == 2


def test_r3_06_adopted_trial_decision_history_reads_preparation_metrics_by_public_adoption_ref(trial_case):
    """Non-A #14：经真实预检 + 正式采用后，用公开 adoption:<receipt_ref> 入口验证决策历史准备指标（含待料未排成员）。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.models.workbench_decision_history import admit_history_query
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.history.metrics import materialize_history_metrics, project_history_metrics
    from core.services.workbench.history.reading import HistoryReader
    from core.services.workbench.history_entries.catalog import read_history_snapshot_context
    from tests.workbench.trial_adoption_support import service as trial_adoption_service

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()

    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    b2_batch_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b2_batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b2_batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": b2_ref,
                    "arrivals": [],
                }],
            }),
        )
    stage_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(
            key="r3-06-hist-stage-run",
            settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"),
        )["run_ref"],
        admit_claim=nullcontext(True),
    )
    draft = create(case, {"base": {"candidate_ref": stage_run["candidates"][0]["candidate_ref"]}}, key="r3-06-hist-draft-01")
    moved_draft = changed(case, draft, start="2026-09-09T12:00:00", machine="M1", operator="O1", key="r3-06-hist-change-01")
    saved = service(case.conn).save(
        moved_draft["draft_ref"], {"name": "R3-06 adopted prep"}, moved_draft["write_context"]["write_token"], "r3-06-hist-save-01"
    )["data"]
    adopter = trial_adoption_service(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    adopted = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "r3-06-hist-adopt-01", INTENT)
    assert adopted["result"] == "committed", adopted

    entry_ref = "adoption:" + adopted["receipt_ref"]
    with TransactionManager(case.conn).transaction():
        _, _, anchors = read_history_snapshot_context(
            case.conn, admit_history_query({"timeline": "official"}, strict_json=True)[0], [entry_ref]
        )
        hist_query, common_window = admit_history_query(
            {
                "metric_keys": ["scheduled_setup_hours", "deferred_setup_hours", "pending_processing_hours"],
                "range_start": "2026-09-09T08:00:00",
                "range_end": "2026-09-11T00:00:00",
            },
            strict_json=True,
        )
        reader = HistoryReader(case.conn, common_window=common_window)
        materialize_history_metrics(reader, anchors[entry_ref], hist_query)
    hist_metrics = project_history_metrics(reader, anchors[entry_ref], hist_query)["metrics"]
    assert hist_metrics["deferred_setup_hours"]["total_count"] == 1
    assert hist_metrics["scheduled_setup_hours"]["total_count"] == 1


def test_a04_exited_unplanned_member_keeps_creation_execution_quantity_across_lifecycle_and_export(trial_case):
    """A04：撤出无槽待料批次 B2 后从 v1 建稿（3 件），再经批次命令改为 4 件；草稿 GET、普通保存回执、方案重开、
    准备导出 CSV 的 unplanned_operations[].operation_effort.after 目标量与剩余量恒为 3，且不计入当前有效汇总。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
    from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
    from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
    from core.services.workbench.trial.preparation import after_preparation_rows, saved_scenario_execution
    from tests.workbench.batch_support import withdraw_batch

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    b2_batch_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=b2_batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            b2_batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": b2_ref,
                    "arrivals": [],
                }],
            }),
        )
    stage_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(
            key="a04-stage-run-01",
            settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"),
        )["run_ref"],
        admit_claim=nullcontext(True),
    )
    cand_ref = stage_run["candidates"][0]["candidate_ref"]
    adopter = candidate_adoption_service(case.conn)
    checked = adopter.preview(cand_ref)
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    v1 = adopter.adopt(cand_ref, checked["write_context"]["write_token"], "a04-adopt-version-01", INTENT)["data"]["official_plan"]

    # 建稿前先撤出无槽待料批次 B2，再从 v1 建稿（此时建稿执行目标量与剩余量均为 3）。
    withdraw_batch(case.conn, "B2")
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="a04-trial-create-01")
    # 建稿后经批次命令把已撤出的 B2 改为 4 件：草稿/保存/重开/导出全链路 B2 的 after 目标量与剩余量必须固定为 3。
    batch_command(case, "B2", quantity=4)

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"], {"name": "A04 exited unplanned"}, reread["write_context"]["write_token"], "a04-trial-save-01"
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        item, = view["unplanned_operations"]
        assert item["operation_ref"] == b2_ref, label
        assert item["reason"]["code"] == "batch_withdrawn", label
        after_effort = item["operation_effort"]["after"]
        assert after_effort["execution_target_quantity"] == 3, (label, after_effort)
        assert after_effort["remaining_quantity"] == 3, (label, after_effort)
        prep_after = view["comparison"]["preparation_common"]["after"]
        assert prep_after["deferred_setup_hours"]["total_count"] == 0, (label, prep_after)
        assert prep_after["unplanned_setup_hours"]["total_count"] == 0, (label, prep_after)
        exported = run_current_js(
            r"""
const TrialExport = h.module('TrialExport.js').default;
const rows = TrialExport.preparation(sourceData.view).text.trim().split('\r\n')
  .map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const head = rows[0];
const op = head.indexOf('工序编号'), side = head.indexOf('安排侧'),
  execTarget = head.indexOf('本次执行目标量'), remain = head.indexOf('本次执行剩余');
const hit = rows.slice(1).find(row => row[op] === sourceData.opRef && row[side] === '当前试调');
assert(hit, 'missing exported after row for exited unplanned member');
return {execTarget: hit[execTarget], remain: hit[remain]};
""",
            {"view": view, "opRef": b2_ref},
        )["result"]
        assert exported == {"execTarget": "3", "remain": "3"}, (label, exported)

    verified = load_verified_scenario(case.conn, saved["scenario_ref"])
    _, _, effective_refs = saved_effective_members(verified.saved, verified.rows, verified.origin)
    assert b2_ref not in effective_refs
    hist_rows = after_preparation_rows(
        saved_operation_efforts(verified.saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
        current_execution=saved_scenario_execution(verified.saved, verified.rows),
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=verified.origin.contexts(verified.rows),
        effective_refs=effective_refs,
    )
    assert all(row["operation_ref"] != b2_ref for row in hist_rows)


def test_r3_07_external_and_unknown_hours_tasks_keep_target_quantity_across_lifecycle(trial_case):
    """R3-07：3 件外协工序与工时未知工序在草稿读取、调整、保存、方案重开中公开 DTO 的 task['quantity'] 均为 3（不再为 None）。
    工时未知的是已撤出批次的背景行（在计划中的批次工时被结构门冻结）。"""

    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(group_id="EG", part_no="P1", start_seq=2, end_seq=2, merge_mode="separate", total_us=None, supplier_id="S1"),
    )
    insert_row(
        case.conn,
        "PartOperations",
        dict(
            part_no="P1", seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external",
            supplier_id="S1", ext_group_id="EG", ext_us=2 * DAY_US, setup_us=None, unit_us=None, status="active",
        ),
    )
    op_ext = case.operation(
        seq=2, op_type_id="EXT", op_type_name="Heat treatment", source="external",
        supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US,
    )
    case.batch("B2")
    op_unknown = case.operation(batch="B2", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op_ext, "machine_id": None, "operator_id": None,
             "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-11T11:00:00"},
            {"op_id": op_unknown, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-11T11:00:00", "end_time": "2026-09-11T14:00:00"},
        ],
    )
    case.conn.commit()
    withdraw_batch(case.conn, "B2")
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": op_ref(case.conn, op_unknown), "fields": {"setup_hours": None, "unit_hours": None}},
                    key="r3-07-clear-hours-01", ref=case.ref("batch", "B2"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="r3-07-create-0001")
    reread = read_draft(case.conn, draft["draft_ref"])
    ext_index = next(i for i, row in enumerate(reread["tasks"]) if row["batch_id"] == "B1" and row["sequence"] == 2)
    adjusted = changed(
        case, reread, task=ext_index, start="2026-09-12T11:00:00", machine=None, operator=None, key="r3-07-change-0001"
    )
    saved = written_scenario(service(case.conn), service(case.conn).save(
        adjusted["draft_ref"], {"name": "R3-07 target quantity"}, adjusted["write_context"]["write_token"], "r3-07-save-000001"
    ))

    for label, view in (
        ("draft_get", reread),
        ("change", adjusted),
        ("scenario_get", saved),
    ):
        by_key = {(task["batch_id"], task["sequence"]): task for task in view["tasks"]}
        external, unknown = by_key["B1", 2], by_key["B2", 1]
        assert external["quantity"] == 3, (label, external)
        assert external["hours"]["basis"] == "calendar_days" and external["hours"]["quantity"] is None
        assert unknown["quantity"] == 3, (label, unknown)
        assert unknown["hours"]["basis"] == "unknown" and unknown["hours"]["quantity"] is None
        assert unknown["duration_reason"] == {"code": "hours_missing", "message": "原准备工时或单件工时缺失。"}, (
            label, unknown,
        )


def test_non_a_03_draft_get_calls_prepare_slot_work_once_for_ordinary_row(trial_case, monkeypatch):
    """Non-A #3：单次草稿 GET 中，普通未报工行通过 evaluation.prepared_slot_work 复用预备结果，prepare_slot_work 仅调用 1 次。"""
    from core.services.workbench.trial import effort as trial_effort

    case = trial_case
    draft = create(case, key="non-a-03-create-01")
    calls = []
    orig_prepare = trial_effort.prepare_slot_work

    def spy_prepare(*args, **kwargs):
        calls.append((args, kwargs))
        return orig_prepare(*args, **kwargs)

    monkeypatch.setattr(trial_effort, "prepare_slot_work", spy_prepare)

    reread = read_draft(case.conn, draft["draft_ref"])
    assert len(reread["tasks"]) == 1
    assert len(calls) == 1


def test_b01_missing_hours_draft_read_frees_its_check_without_cycle_collection(trial_case, monkeypatch):
    """B-01：缺工时行的草稿核对估时（``TrialValidator.draft_row_work``）与任务投影（``slot_hours_result``）交回纯值拒绝
    （``WorkRejection``），不带异常栈帧：关掉自动循环回收，一次草稿读取返回后，这次读取的核对器与它的工时准备随引用计数
    当场释放，不靠循环回收。缺工时的是从历史第一版建稿的参与行 B2：撤出后第二版不含它，再经公开逐道改工序清空工时（在计划
    中的批次工时被结构门冻结）。"""
    case = trial_case
    case.batch("B2")
    op2 = case.operation(batch="B2", seq=1, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    rows_b1 = [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}]
    row_b2 = {"op_id": op2, "machine_id": "M2", "operator_id": "O2",
              "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}
    publish_official_plan(case.conn, 1, rows_b1 + [row_b2])
    case.conn.commit()
    withdraw_batch(case.conn, "B2")
    publish_official_plan(case.conn, 2, rows_b1, adopted_at="2026-09-09T09:00:00")
    case.conn.commit()
    response = post(batch_route_client(case.conn), "operation_update",
                    {"operation_ref": op_ref(case.conn, op2), "fields": {"setup_hours": None, "unit_hours": None}},
                    key="b01-clear-hours-01", ref=case.ref("batch", "B2"))
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="b01-gc-create-0001")
    missing = WorkRejection("hours_missing", "原准备工时或单件工时缺失。")
    estimated, projected = [], []
    real_draft_row_work = TrialValidator.draft_row_work

    def draft_row_work(self, row, *, point_proven):
        work = real_draft_row_work(self, row, point_proven=point_proven)
        estimated.append((weakref.ref(self), work))
        return work

    def projected_hours(row, **kwargs):
        result = slot_hours_result(row, **kwargs)
        projected.append((weakref.ref(kwargs["prepared_slot_work"]), result))
        return result

    monkeypatch.setattr(TrialValidator, "draft_row_work", draft_row_work)
    monkeypatch.setattr("core.services.workbench.trial.projection.slot_hours_result", projected_hours)
    gc.collect()
    gc.disable()
    try:
        reread = read_draft(case.conn, draft["draft_ref"])
        # 前置：这次读取的核对估时与任务投影都交回了这一条拒绝值，公开读数也是它。
        assert missing in [work for _check, work in estimated]
        assert missing in [result for _prepared, result in projected]
        task = next(task for task in reread["tasks"] if task["batch_id"] == "B2")
        assert task["duration_reason"] == {"code": missing.code, "message": missing.message}
        assert [item["task_ref"] for item in reread["validation"]["issues"]
                if (item["code"], item["message"]) == (missing.code, missing.message)] == [task["task_ref"]]
        assert [check() for check, _work in estimated] == [None] * len(estimated)
        assert [prepared() for prepared, _result in projected] == [None] * len(projected)
    finally:
        gc.enable()


def test_r5_a1_moved_effective_row_completed_live_syncs_ledger_and_detail_across_lifecycle(trial_case):
    """R5-A1：有效自制行移槽后现场报齐 3 件，草稿 GET、普通保存、方案重开三处的顶层 operation_effort 与任务明细
    remaining_quantity 均为 0、角色/准备状态一致为 completed/already_completed，同时保留原编辑 slot_quantity 与标准工时。"""
    import pytest


    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "r5-a1-moved-complete-v1", "B1", start_date="2026-09-09")
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r5-a1-moved-complete-create")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M1", operator="O1", key="r5-a1-moved-complete-change"
    )
    assert moved["operation_effort"]["items"][0]["slot_quantity"] == 3
    assert moved["operation_effort"]["items"][0]["required_standard_hours"] == pytest.approx(3.5)

    # 移槽后现场报齐 3 件。
    reported = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:30:00",
            effective_processing_hours=3.5,
        ),
    )
    assert reported["result"] == "committed", reported

    reread = read_draft(case.conn, moved["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R5-A1 moved completed"},
        reread["write_context"]["write_token"],
        "r5-a1-moved-complete-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        item, = view["operation_effort"]["items"]
        task, = view["tasks"]
        after = task["operation_effort"]["after"]
        assert item["slot_quantity"] == 3, (label, item)
        assert item["setup_standard_hours"] == pytest.approx(2.0), (label, item)
        assert item["processing_standard_hours"] == pytest.approx(1.5), (label, item)
        assert item["required_standard_hours"] == pytest.approx(3.5), (label, item)
        assert item["execution_target_quantity"] == 3 and item["remaining_quantity"] == 0, (label, item)
        assert item["requirement_role"] == "completed" and item["setup_state"] == "already_completed", (label, item)
        assert item["data_gaps"] == [], (label, item)
        assert after["remaining_quantity"] == 0, (label, after)
        assert after["requirement_role"] == "completed" and after["setup_state"] == "already_completed", (label, after)
        assert after["allocation_state"] == "completed", (label, after)
        assert after["setup_standard_hours"] == pytest.approx(2.0), (label, after)
        assert after["processing_standard_hours"] == pytest.approx(1.5), (label, after)
        assert after["required_standard_hours"] == pytest.approx(3.5), (label, after)
        assert view["comparison"]["preparation_common"]["after"]["scheduled_setup_hours"]["value"] == 0, label


def test_r5_a1_exited_background_row_reentered_and_completed_stays_anchored_at_creation(trial_case):
    """R5-A1：建稿前已撤出且未报工的 3 件背景行，后来重新入计划并报齐，草稿 GET、保存、重开与 CSV 数据源中
    该背景行的 after 余量仍为 3、角色/状态仍锚定建稿未报工时点（不被现场执行污染为 completed/already_completed）。"""
    from tests.workbench.batch_support import withdraw_batch

    case = trial_case
    case.batch("B2", quantity=3)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    v1 = _adopted_version(case, "r5-a1-exited-bg-v1", "B1", "B2", start_date="2026-09-09")
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    # 建稿前先撤出未报工的 B1（3 件），再从 v1 建稿。
    withdraw_batch(case.conn, "B1")
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r5-a1-exited-bg-create")

    # 随后现场将 B1 重新纳入正式计划 v2 并报齐 3 件。
    v2 = _adopted_version(case, "r5-a1-exited-bg-v2", "B1", "B2", start_date="2026-09-09")
    reported = case.command(
        "create",
        case.task(v2, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
        ),
    )
    assert reported["result"] == "committed", reported

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R5-A1 exited background"},
        reread["write_context"]["write_token"],
        "r5-a1-exited-bg-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        ledger_by_op = {item["operation_ref"]: item for item in view["operation_effort"]["items"]}
        b1_ledger = ledger_by_op[b1_ref]
        b1_task = next(task for task in view["tasks"] if task["operation_ref"] == b1_ref)
        b1_after = b1_task["operation_effort"]["after"]
        assert b1_ledger["remaining_quantity"] == 3, (label, b1_ledger)
        assert b1_ledger["execution_target_quantity"] == 3, (label, b1_ledger)
        assert b1_ledger["requirement_role"] == "retained", (label, b1_ledger)
        assert b1_ledger["setup_state"] != "already_completed", (label, b1_ledger)
        assert b1_after["remaining_quantity"] == 3, (label, b1_after)
        assert b1_after["requirement_role"] == "retained", (label, b1_after)
        assert b1_after["setup_state"] != "already_completed", (label, b1_after)
        exported = run_current_js(
            r"""
const TrialExport = h.module('TrialExport.js').default;
const rows = TrialExport.preparation(sourceData.view).text.trim().split('\r\n')
  .map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const head = rows[0];
const op = head.indexOf('工序编号'), side = head.indexOf('安排侧'),
  remain = head.indexOf('本次执行剩余'), role = head.indexOf('工序安排'), setup = head.indexOf('准备状态');
assert(op >= 0 && side >= 0 && remain >= 0 && role >= 0 && setup >= 0, 'missing expected CSV headers');
const hit = rows.slice(1).find(row => row[op] === sourceData.opRef && row[side] === '当前试调');
assert(hit, 'missing exported after row for exited background task');
return {remain: hit[remain], role: hit[role], setup: hit[setup]};
""",
            {"view": view, "opRef": b1_ref},
        )["result"]
        assert exported["remain"] == "3", (label, exported)
        assert "完工" not in exported["role"] and "完工" not in exported["setup"], (label, exported)


def test_r5_a1_same_position_reconfirm_after_pause_cancel_and_void_updates_slot_quantity(trial_case):
    """R5-A1：暂停 2 件移槽至 13:00 → 取消暂停并撤报回 3 件 → 在完全同几何的同位置 13:00 重新提交 change，
    返回 committed 推进修订并把槽账 slot_quantity 更新为 3；再次同参数提交返回 unchanged。"""
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = trial_case
    batch_command(case, "B1", quantity=3)
    # 准备 2 小时、单件 0 使 2 件与 3 件的时段几何同为 13:00-15:00，精准验证同几何刷新槽账。
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "r5-a1-same-pos-v1", "B1", start_date="2026-09-10")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r5-a1-same-pos-create")

    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-10T08:00:00",
            actual_end="2026-09-10T09:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert rep["result"] == "committed", rep
    report = rep["data"]["rows"][0]

    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 30))
    paused = progress.register_pause(
        op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="r5-a1-same-pos-pause-01"
    )
    assert paused["result"] == "committed", paused
    pause_ref = paused["data"]["pause_ref"]

    reread_paused = read_draft(case.conn, draft["draft_ref"])
    moved = change(
        case, reread_paused, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="r5-a1-same-pos-drag-01"
    )
    assert moved["result"] == "committed", moved
    moved_data = read_draft(case.conn, draft["draft_ref"])
    assert moved_data["tasks"][0]["start"] == "2026-09-10T13:00:00"
    assert moved_data["tasks"][0]["end"] == "2026-09-10T15:00:00"
    assert moved_data["operation_effort"]["items"][0]["slot_quantity"] == 2

    # 取消暂停并撤报回 3 件。
    assert progress.cancel_pause(
        op_ref, {"pause_ref": pause_ref}, request_key="r5-a1-same-pos-cancel-01"
    )["result"] == "committed"
    voided = case.command(
        "report_void",
        report["report_ref"],
        {"original_revision_ref": report["revision_ref"], "reason": "误报撤销", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided

    reread = read_draft(case.conn, moved_data["draft_ref"])
    assert reread["operation_effort"]["items"][0]["slot_quantity"] == 2
    assert reread["operation_effort"]["items"][0]["remaining_quantity"] == 3

    reconfirmed = change(
        case, reread, start="2026-09-10T13:00:00", machine="M1", operator="O1", key="r5-a1-same-pos-reconfirm-01"
    )
    assert reconfirmed["result"] == "committed", reconfirmed
    reconfirmed_data = read_draft(case.conn, reread["draft_ref"])
    assert reconfirmed["data"]["revision"] == reconfirmed_data["revision"] == reread["revision"] + 1
    assert reconfirmed_data["tasks"][0]["start"] == "2026-09-10T13:00:00"
    assert reconfirmed_data["tasks"][0]["end"] == "2026-09-10T15:00:00"
    assert reconfirmed_data["operation_effort"]["items"][0]["slot_quantity"] == 3
    assert reconfirmed_data["operation_effort"]["items"][0]["remaining_quantity"] == 3

    unchanged = change(
        case,
        reconfirmed_data,
        start="2026-09-10T13:00:00",
        machine="M1",
        operator="O1",
        key="r5-a1-same-pos-reconfirm-02",
    )
    assert unchanged["result"] == "unchanged", unchanged
    assert unchanged["data"]["revision"] == reconfirmed_data["revision"]


def test_r6_a1_moved_new_slot_paused_live_preserves_slot_quantity_and_hours_across_lifecycle(trial_case):
    """R6-A1：① 有效自制行移至新槽（3 件/3h）后现场报 1 件并暂停：草稿 GET、普通保存、方案重开三入口的账本、
    准备明细与任务卡片工时全部保持已确认新槽 slot_quantity=3 / 3.0h，同时同步 remaining_quantity=2，并照常提示
    calendar_duration_conflict 引导重调。"""
    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    v1 = _adopted_version(case, "r6-a1-moved-pause-v1", "B1", start_date="2026-09-09")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r6-a1-moved-pause-create")
    moved = changed(
        case, draft, start="2026-09-09T13:00:00", machine="M1", operator="O1", key="r6-a1-moved-pause-change"
    )
    assert moved["operation_effort"]["items"][0]["slot_quantity"] == 3
    assert moved["operation_effort"]["items"][0]["required_standard_hours"] == pytest.approx(3.0)
    assert moved["tasks"][0]["hours"]["total_hours"] == pytest.approx(3.0)

    rep = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 30))
    paused = progress.register_pause(
        op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="r6-a1-moved-pause-reg"
    )
    assert paused["result"] == "committed", paused

    reread = read_draft(case.conn, moved["draft_ref"])
    assert any(item["code"] == "calendar_duration_conflict" for item in reread["validation"]["issues"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R6-A1 moved paused"},
        reread["write_context"]["write_token"],
        "r6-a1-moved-pause-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        item, = view["operation_effort"]["items"]
        task, = view["tasks"]
        after = task["operation_effort"]["after"]
        assert item["slot_quantity"] == 3, (label, item)
        assert item["setup_standard_hours"] == pytest.approx(0.0), (label, item)
        assert item["processing_standard_hours"] == pytest.approx(3.0), (label, item)
        assert item["required_standard_hours"] == pytest.approx(3.0), (label, item)
        assert item["execution_target_quantity"] == 3 and item["remaining_quantity"] == 2, (label, item)
        assert item["requirement_role"] == "new_schedule" and item["setup_state"] == "pending", (label, item)
        assert after["required_standard_hours"] == pytest.approx(3.0), (label, after)
        assert after["execution_target_quantity"] == 3 and after["remaining_quantity"] == 2, (label, after)
        assert after["requirement_role"] == "new_schedule" and after["setup_state"] == "pending", (label, after)
        assert task["hours"]["quantity"] == 3, (label, task["hours"])
        assert task["hours"]["total_hours"] == pytest.approx(3.0), (label, task["hours"])


def test_r6_a1_exited_background_row_reentered_and_paused_stays_anchored_at_creation(trial_case):
    """R6-A1：② 建稿前已退出 B1（3 件/3h）在建稿后重新纳入正式版并报 1 件暂停：草稿 GET、普通保存、方案重开三入口的
    背景卡工时、背景卡 execution、账本与准备明细均锚定建稿时点（3.0h / remaining=3），且一步保存并采用归档同样保持一致。"""
    import pytest

    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from tests.workbench.batch_support import withdraw_batch
    from tests.workbench.trial_adoption_support import api as adoption_api
    from tests.workbench.trial_support import read_scenario

    case = trial_case
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=3)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    v1 = _adopted_version(case, "r6-a1-exited-pause-v1", "B1", "B2", start_date="2026-09-09")
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]

    withdraw_batch(case.conn, "B1")
    case.conn.commit()
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r6-a1-exited-pause-create")

    # 同基线先改已退出批次 B1 数量为 4，验证一步保存并采用（_adopt_archive_source）写入的背景卡 execution 同样锚定建稿时点 3 件。
    draft_for_adopt = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="r6-a1-exited-adopt-create")
    batch_command(case, "B1", quantity=4)
    client = adoption_api(case)
    base_path = "/api/workbench/v1/trial/drafts/" + draft_for_adopt["draft_ref"]
    prev_resp = client.post(base_path + "/save-and-adopt-preview", json={"expected_revision": draft_for_adopt["revision"]})
    assert prev_resp.status_code == 200, prev_resp.get_json()
    prev_data = prev_resp.get_json()["data"]
    assert prev_data["validation"]["can_adopt"] is True, prev_data["validation"]
    sa_resp = client.post(
        base_path + "/save-and-adopt",
        json={
            "write_token": prev_data["write_context"]["write_token"],
            "request_key": "r6-a1-exited-save-adopt-01",
            "input": {"name": "R6-A1 save and adopt", "reason": "验证背景卡归档执行时点", "declared_operator": "计划员"},
        },
    )
    assert sa_resp.status_code == 200, sa_resp.get_json()
    adopted_reopened = read_scenario(case.conn, sa_resp.get_json()["data"]["scenario_ref"])
    adopted_b1 = next(task for task in adopted_reopened["tasks"] if task["operation_ref"] == b1_ref)
    assert adopted_b1["execution"]["target_quantity"] == 3
    assert adopted_b1["execution"]["remaining_quantity"] == 3
    assert adopted_b1["hours"]["total_hours"] == pytest.approx(3.0)

    # 恢复 B1 为 3 件并重新纳入正式版，报 1 件后注册暂停。
    batch_command(case, "B1", quantity=3)
    v_reentered = _adopted_version(case, "r6-a1-exited-pause-v2", "B1", "B2", start_date="2026-09-09")
    rep = case.command(
        "create",
        case.task(v_reentered, case.op_id),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
        ),
    )
    assert rep["result"] == "committed", rep
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 9, 9, 30))
    paused = progress.register_pause(
        b1_ref, {"reason": "重新纳回后暂停", "declared_operator": "班长"}, request_key="r6-a1-exited-pause-reg"
    )
    assert paused["result"] == "committed", paused

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R6-A1 exited paused"},
        reread["write_context"]["write_token"],
        "r6-a1-exited-pause-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        ledger_by_op = {item["operation_ref"]: item for item in view["operation_effort"]["items"]}
        b1_ledger = ledger_by_op[b1_ref]
        b1_task = next(task for task in view["tasks"] if task["operation_ref"] == b1_ref)
        b1_after = b1_task["operation_effort"]["after"]
        assert b1_task["execution"]["remaining_quantity"] == 3, (label, b1_task["execution"])
        assert b1_task["execution"]["open_pause"] is None, (label, b1_task["execution"])
        assert b1_task["hours"]["quantity"] == 3, (label, b1_task["hours"])
        assert b1_task["hours"]["total_hours"] == pytest.approx(3.0), (label, b1_task["hours"])
        assert b1_ledger["remaining_quantity"] == 3, (label, b1_ledger)
        assert b1_ledger["required_standard_hours"] == pytest.approx(3.0), (label, b1_ledger)
        assert b1_after["remaining_quantity"] == 3, (label, b1_after)
        assert b1_after["required_standard_hours"] == pytest.approx(3.0), (label, b1_after)


def test_r6_a2_revoked_completion_before_draft_resets_setup_state_across_lifecycle_and_export(trial_case):
    """R6-A2：候选建稿前已完工 -> 建稿后撤销唯一完工报工回到 unreported：三入口及准备导出 CSV 下，有准备定额时
    requirement_role='retained' 且 setup_state='pending'，无准备定额时 setup_state='unknown'，绝不残留 already_completed。"""

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    b1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]

    def _assert_views(draft_ref, op_ref, expected_setup_state, expected_csv_setup, name_prefix):
        reread = read_draft(case.conn, draft_ref)
        saved = written_scenario(service(case.conn), service(case.conn).save(
            reread["draft_ref"],
            {"name": name_prefix},
            reread["write_context"]["write_token"],
            name_prefix + "-save",
        ))
        for label, view in (("draft_get", reread), ("scenario_get", saved)):
            item = next(x for x in view["operation_effort"]["items"] if x["operation_ref"] == op_ref)
            task = next(x for x in view["tasks"] if x["operation_ref"] == op_ref)
            after = task["operation_effort"]["after"]
            assert item["requirement_role"] == "retained", (name_prefix, label, item)
            assert item["setup_state"] == expected_setup_state, (name_prefix, label, item)
            assert item["remaining_quantity"] == 3, (name_prefix, label, item)
            assert after["requirement_role"] == "retained", (name_prefix, label, after)
            assert after["setup_state"] == expected_setup_state, (name_prefix, label, after)
            assert after["remaining_quantity"] == 3, (name_prefix, label, after)
            exported = run_current_js(
                r"""
const TrialExport = h.module('TrialExport.js').default;
const rows = TrialExport.preparation(sourceData.view).text.trim().split('\r\n')
  .map(row => row.split(',').map(cell => cell.replace(/^\uFEFF/, '').replace(/^"|"$/g, '')));
const head = rows[0];
const op = head.indexOf('工序编号'), side = head.indexOf('安排侧'),
  role = head.indexOf('工序安排'), setup = head.indexOf('准备状态');
const hit = rows.slice(1).find(row => row[op] === sourceData.opRef && row[side] === '当前试调');
assert(hit, 'missing exported after row');
return {role: hit[role], setup: hit[setup]};
""",
                {"view": view, "opRef": op_ref},
            )["result"]
            assert exported == {"role": "保留原安排", "setup": expected_csv_setup}, (name_prefix, label, exported)

    # 场景 1：B1 已有排产保存的准备定额（来自 v1 采用）并报齐完工，随后生成候选 cand_known（此时 B1 种子账本
    # setup_standard_us 已知且 setup_state='already_completed'）并建稿 -> 撤销唯一完工报工 -> 恢复 pending。
    v1 = _adopted_version(case, "r6-a2-revoked-v1", "B1", start_date="2026-09-09")
    rep_b1 = case.command(
        "create",
        case.task(v1, case.op_id),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=3.0,
        ),
    )
    assert rep_b1["result"] == "committed", rep_b1
    b1_report = rep_b1["data"]["rows"][0]
    run_known = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r6-a2-revoked-run-known", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    cand_known = run_known["candidates"][0]["candidate_ref"]
    draft_known = create(case, {"base": {"candidate_ref": cand_known}}, key="r6-a2-revoked-draft-known")
    b1_before_void = next(x for x in draft_known["operation_effort"]["items"] if x["operation_ref"] == b1_ref)
    assert b1_before_void["setup_standard_hours"] is not None
    assert b1_before_void["setup_state"] == "already_completed"

    void_b1 = case.command(
        "report_void",
        b1_report["report_ref"],
        {"original_revision_ref": b1_report["revision_ref"], "reason": "撤销误报完工", "declared_operator": "班长"},
    )
    assert void_b1["result"] == "committed", void_b1
    _assert_views(draft_known["draft_ref"], b1_ref, "pending", "尚需准备", "r6-a2-revoked-known")

    # 场景 2：B2 在无运行时工时账本的正式计划 v2 上报齐完工，随后生成候选 cand_unknown（此时 B2 种子账本
    # setup_standard_us=None 且 setup_state='already_completed'）并建稿 -> 撤销唯一完工报工 -> 恢复 unknown。
    publish_official_plan(
        case.conn,
        v1 + 1,
        [
            {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"},
            {"op_id": op_b2, "machine_id": "M2", "operator_id": "O2",
             "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:30:00"},
        ],
    )
    case.conn.commit()
    rep_b2 = case.command(
        "create",
        case.task(v1 + 1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep_b2["result"] == "committed", rep_b2
    b2_report = rep_b2["data"]["rows"][0]

    run_unknown = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r6-a2-revoked-run-unknown", settings=case.settings("B1", "B2", start_date="2026-09-09"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    cand_unknown = run_unknown["candidates"][0]["candidate_ref"]
    draft_unknown = create(case, {"base": {"candidate_ref": cand_unknown}}, key="r6-a2-revoked-draft-unknown")
    b2_before_void = next(x for x in draft_unknown["operation_effort"]["items"] if x["operation_ref"] == b2_ref)
    assert b2_before_void["setup_standard_hours"] is None
    assert b2_before_void["setup_state"] == "already_completed"

    void_b2 = case.command(
        "report_void",
        b2_report["report_ref"],
        {"original_revision_ref": b2_report["revision_ref"], "reason": "撤销误报完工", "declared_operator": "班长"},
    )
    assert void_b2["result"] == "committed", void_b2
    _assert_views(draft_unknown["draft_ref"], b2_ref, "unknown", "准备记录缺失", "r6-a2-revoked-unknown")


def test_r7_a3_closed_out_unarranged_voided_completion_reverts_effort_and_preparation_when_source_completed(trial_case):
    """R7-A3（来源 COMPLETED）：B2（3 件）建稿前报齐并在候选 09-10 窗口整批结案无槽，建稿后在仍含 B2 的正式版 v1 公开冲销
    唯一完工报工；草稿重读、普通保存、方案重开与历史准备行不再输出 completed / remaining_quantity=0 / already_completed /
    0 小时完成态，而是按未完成余量 3 件与 runtime_requirement_missing 如实呈现，同时 M2 结案占用与换型前序仍按准入冻结。"""
    from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
    from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
    from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
    from core.services.workbench.trial.preparation import after_preparation_rows, saved_scenario_execution

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.batch("B3", quantity=3)
    case.operation("B3", seq=1, op_type_id="T2", op_type_name="Drilling", machine_id="M2", operator_id="O2",
                   setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    m2_ref = case.ref("machine", "M2")

    v1 = _adopted_version(case, "r7-a3-src-completed-v1", "B1", "B2", "B3", start_date="2026-09-09")
    rep_b2 = case.command(
        "create",
        case.task(v1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=m2_ref,
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep_b2["result"] == "committed", rep_b2
    b2_report = rep_b2["data"]["rows"][0]

    # 候选起日 09-10 晚于 B2 完工日 09-09：B2 整批结案无槽且来源工时账为 COMPLETED。
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r7-a3-src-completed-run", settings=case.settings("B1", "B2", "B3", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    assert run is not None
    cand_ref = run["candidates"][0]["candidate_ref"]
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r7-a3-src-completed-draft")

    assert all(task["operation_ref"] != b2_ref for task in draft["tasks"])
    assert draft["scope_complete"] is True and draft["unplanned_operations"] == []
    before_void_ledger = {item["operation_ref"]: item for item in draft["operation_effort"]["items"]}
    assert before_void_ledger[b2_ref]["requirement_role"] == "completed"
    assert before_void_ledger[b2_ref]["remaining_quantity"] == 0
    assert before_void_ledger[b2_ref]["required_standard_hours"] == 0.0
    before_prep = draft["comparison"]["preparation_common"]
    assert [row["operation_ref"] for row in before_prep["closed_out_operations"]] == [b2_ref]
    assert before_prep["closed_out_operations"][0]["operation_effort"]["counted_in_after"] is True
    assert before_prep["closed_out_operations"][0]["operation_effort"]["frozen_reason"] is None
    assert before_prep["role_totals"]["after"]["completed"]["count"] == 1
    assert b2_ref in before_prep["coverage"]["after"]["completed"]
    assert before_prep["after"]["unplanned_setup_hours"]["total_count"] == 0
    m2_cap_before = next(r for r in draft["capacity"]["resources"] if r["resource_ref"] == m2_ref)
    assert m2_cap_before["occupied_hours"] > 0, m2_cap_before
    m2_switches_before = [e for e in draft["comparison"]["changeover_common"]["after"]["events"] if e["machine_ref"] == m2_ref]
    assert any(e["previous_operation_ref"] == b2_ref for e in m2_switches_before), m2_switches_before
    b2_before_impact = next(row for row in draft["impacts"] if row["batch_id"] == "B2")
    assert b2_before_impact["op_total"] == 0, b2_before_impact
    assert b2_before_impact["after"]["delivery_source"] == "closed_out_actual", b2_before_impact
    assert b2_before_impact["after"]["unscheduled_operation_count"] == 0, b2_before_impact

    # 在仍含 B2 的正式版 v1 环境下公开冲销唯一完工报工。
    voided = case.command(
        "report_void",
        b2_report["report_ref"],
        {"original_revision_ref": b2_report["revision_ref"], "reason": "冲销误报完工", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R7-A3 source completed voided"},
        reread["write_context"]["write_token"],
        "r7-a3-src-completed-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        ledger_refs = {item["operation_ref"] for item in view["operation_effort"]["items"]}
        assert b2_ref not in ledger_refs, (label, view["operation_effort"]["items"])
        assert view["scope_complete"] is False, label
        b2_unplanned, = view["unplanned_operations"]
        assert b2_unplanned["operation_ref"] == b2_ref, (label, b2_unplanned)
        assert b2_unplanned["reason"] == {
            "code": "base_operation_unscheduled",
            "message": "这道工序在基础方案中没有安排。",
        }, (label, b2_unplanned)
        assert b2_unplanned["operation_effort"]["counted_in_after"] is True, label
        assert b2_unplanned["operation_effort"]["frozen_reason"] is None, label
        assert b2_unplanned["operation_effort"]["after"]["allocation_state"] == "unplanned", label
        prep = view["comparison"]["preparation_common"]
        assert prep["closed_out_operations"] == [], (label, prep["closed_out_operations"])
        assert prep["role_totals"]["after"]["completed"]["count"] == 0, (label, prep["role_totals"])
        assert b2_ref in prep["coverage"]["after"]["unplanned"], (label, prep["coverage"])
        assert b2_ref not in prep["coverage"]["after"]["completed"], (label, prep["coverage"])
        assert prep["after"]["unplanned_setup_hours"]["total_count"] == 1, (label, prep["after"])
        assert prep["after"]["unplanned_setup_hours"]["unknown_count"] == 1, (label, prep["after"])
        assert prep["after"]["unplanned_setup_hours"]["state"] == "unavailable", (label, prep["after"])
        # R15-A4：准备汇总差值与决策总览同源（metric_delta），保留缺值一侧的原因与两侧各自的状态。
        unplanned_delta = prep["deltas"]["unplanned_setup_hours"]
        assert unplanned_delta["state"] == "unavailable", (label, unplanned_delta)
        assert unplanned_delta["reason"]["code"] == "runtime_requirement_missing", (label, unplanned_delta)
        assert (unplanned_delta["reference_state"], unplanned_delta["selected_state"]) == ("not_applicable", "unavailable"), (label, unplanned_delta)
        assert prep["after"]["pending_setup_hours"]["unknown_count"] == 1, (label, prep["after"])
        m2_cap_after = next(r for r in view["capacity"]["resources"] if r["resource_ref"] == m2_ref)
        assert m2_cap_after["occupied_hours"] == m2_cap_before["occupied_hours"], (label, m2_cap_after, m2_cap_before)
        m2_switches_after = [
            e for e in view["comparison"]["changeover_common"]["after"]["events"] if e["machine_ref"] == m2_ref
        ]
        assert any(e["previous_operation_ref"] == b2_ref for e in m2_switches_after), (label, m2_switches_after)
        b2_impact = next(row for row in view["impacts"] if row["batch_id"] == "B2")
        assert b2_impact["op_total"] == 1, (label, b2_impact)
        b2_after = b2_impact["after"]
        assert b2_after["delivery_source"] == "planned", (label, b2_after)
        assert b2_after["unscheduled_operation_count"] == 1, (label, b2_after)
        assert b2_after["ordinary_unscheduled_operation_count"] == 1, (label, b2_after)
        assert b2_after["deferred_operation_count"] == 0, (label, b2_after)
        assert b2_after["scheduled_operation_count"] == 0, (label, b2_after)
        assert b2_impact["new_finish_at"] is None and b2_after["partial_planned_finish"] is None, (label, b2_impact)

    verified = load_verified_scenario(case.conn, saved["scenario_ref"])
    _, _, effective_refs = saved_effective_members(verified.saved, verified.rows, verified.origin)
    saved_exec = saved_scenario_execution(verified.saved, verified.rows)
    hist_rows = after_preparation_rows(
        saved_operation_efforts(verified.saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
        current_execution=saved_exec,
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=verified.origin.contexts(verified.rows),
        effective_refs=effective_refs,
    )
    hist_b2 = next(row for row in hist_rows if row["operation_ref"] == b2_ref)
    assert hist_b2["allocation_state"] == "unplanned", hist_b2
    assert hist_b2["remaining_quantity"] == 3, hist_b2
    assert hist_b2["setup_state"] == "unknown", hist_b2
    assert hist_b2["requirement_role"] == "unknown", hist_b2
    assert hist_b2["state"] == "unavailable", hist_b2
    assert hist_b2["required_standard_us"] is None, hist_b2
    assert any(gap["code"] == "runtime_requirement_missing" for gap in hist_b2["data_gaps"]), hist_b2


def test_r7_a3_closed_out_unarranged_voided_completion_restores_deferred_source_effort_and_setup_state(trial_case):
    """R7-A3 / R9-A1（来源 NOT_SCHEDULED 待料）：旧候选 09-10 中 B2 缺料待料无槽（not_scheduled），随后到料排进 v1
    并于 09-09 报齐完工；从旧候选建稿时 B2 整批结案无槽，建稿后在 v1 公开冲销完工报工：三入口与历史准备行均恢复
    allocation_state='deferred'、remaining_quantity=3、requirement_role='not_scheduled'，影响账单恢复 op_total=1
    且当前侧交付恢复 unscheduled_operation_count=1 / deferred_operation_count=1，不再显示 completed/0 小时，且 M2
    结案占用按准入冻结。"""
    from datetime import date

    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import material_row_key, normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
    from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
    from core.services.workbench.facts.trial_scenario_archive import saved_effective_members
    from core.services.workbench.trial.preparation import after_preparation_rows, saved_scenario_execution

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    b2_batch_ref = case.ref("batch", "B2")
    m2_ref = case.ref("machine", "M2")

    def _set_b2_steel(available: int, row_key):
        with TransactionManager(case.conn).transaction():
            scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                                   mode="single_instance", target_ref=b2_batch_ref)
            WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_batch_ref, normalize_material_changes({
                "removed_keys": [],
                "rows": [{"row_key": row_key, "material_ref": case.ref("material", "STEEL"),
                          "required_quantity": 3, "available_quantity": available, "operation_ref": b2_ref, "arrivals": []}],
            }))

    _set_b2_steel(0, None)
    old_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(
            key="r7-a3-deferred-old-run",
            settings=case.settings("B1", "B2", start_date="2026-09-10", material_strategy="stage"),
        )["run_ref"],
        admit_claim=nullcontext(True),
    )
    assert old_run is not None
    old_cand = old_run["candidates"][0]["candidate_ref"]

    # 到料后排进 v1 并在 09-09 报齐完工。
    _set_b2_steel(3, material_row_key(b2_batch_ref, 1))
    v1 = _adopted_version(case, "r7-a3-deferred-v1", "B1", "B2", start_date="2026-09-09")
    rep_b2 = case.command(
        "create",
        case.task(v1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=m2_ref,
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep_b2["result"] == "committed", rep_b2
    b2_report = rep_b2["data"]["rows"][0]

    draft = create(case, {"base": {"candidate_ref": old_cand}}, key="r7-a3-deferred-draft")
    assert draft["scope_complete"] is True and draft["unplanned_operations"] == []
    before_ledger = {item["operation_ref"]: item for item in draft["operation_effort"]["items"]}
    assert before_ledger[b2_ref]["requirement_role"] == "completed"
    assert before_ledger[b2_ref]["remaining_quantity"] == 0
    before_prep = draft["comparison"]["preparation_common"]
    assert [row["operation_ref"] for row in before_prep["closed_out_operations"]] == [b2_ref]
    assert before_prep["role_totals"]["after"]["completed"]["count"] == 1
    assert b2_ref in before_prep["coverage"]["after"]["completed"]
    assert before_prep["after"]["deferred_setup_hours"]["total_count"] == 0
    m2_cap_before = next(r for r in draft["capacity"]["resources"] if r["resource_ref"] == m2_ref)
    assert m2_cap_before["occupied_hours"] > 0, m2_cap_before
    b2_before_impact = next(row for row in draft["impacts"] if row["batch_id"] == "B2")
    assert b2_before_impact["op_total"] == 0, b2_before_impact
    assert b2_before_impact["after"]["delivery_source"] == "closed_out_actual", b2_before_impact
    assert b2_before_impact["after"]["unscheduled_operation_count"] == 0, b2_before_impact

    voided = case.command(
        "report_void",
        b2_report["report_ref"],
        {"original_revision_ref": b2_report["revision_ref"], "reason": "冲销待料结案报工", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R7-A3 deferred closed-out voided"},
        reread["write_context"]["write_token"],
        "r7-a3-deferred-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        ledger_by_ref = {item["operation_ref"]: item for item in view["operation_effort"]["items"]}
        b2_item = ledger_by_ref[b2_ref]
        assert b2_item["requirement_role"] == "not_scheduled", (label, b2_item)
        assert b2_item["remaining_quantity"] == 3, (label, b2_item)
        assert b2_item["setup_state"] != "already_completed", (label, b2_item)
        assert view["scope_complete"] is False, label
        b2_unplanned, = view["unplanned_operations"]
        assert b2_unplanned["operation_ref"] == b2_ref, (label, b2_unplanned)
        assert b2_unplanned["reason"] == {
            "code": "base_operation_unscheduled",
            "message": "这道工序在基础方案中因待料暂缓安排。",
        }, (label, b2_unplanned)
        assert b2_unplanned["operation_effort"]["counted_in_after"] is True, label
        assert b2_unplanned["operation_effort"]["frozen_reason"] is None, label
        assert b2_unplanned["operation_effort"]["after"]["allocation_state"] == "deferred", label
        prep = view["comparison"]["preparation_common"]
        assert prep["closed_out_operations"] == [], (label, prep["closed_out_operations"])
        assert prep["role_totals"]["after"]["completed"]["count"] == 0, (label, prep["role_totals"])
        assert b2_ref in prep["coverage"]["after"]["deferred"], (label, prep["coverage"])
        assert b2_ref not in prep["coverage"]["after"]["completed"], (label, prep["coverage"])
        assert prep["after"]["deferred_setup_hours"]["total_count"] == 1, (label, prep["after"])
        m2_cap_after = next(r for r in view["capacity"]["resources"] if r["resource_ref"] == m2_ref)
        assert m2_cap_after["occupied_hours"] == m2_cap_before["occupied_hours"], (label, m2_cap_after, m2_cap_before)
        b2_impact = next(row for row in view["impacts"] if row["batch_id"] == "B2")
        assert b2_impact["op_total"] == 1, (label, b2_impact)
        b2_after = b2_impact["after"]
        assert b2_after["delivery_source"] == "planned", (label, b2_after)
        assert b2_after["unscheduled_operation_count"] == 1, (label, b2_after)
        assert b2_after["deferred_operation_count"] == 1, (label, b2_after)
        assert b2_after["ordinary_unscheduled_operation_count"] == 0, (label, b2_after)
        assert b2_after["scheduled_operation_count"] == 0, (label, b2_after)
        assert b2_impact["new_finish_at"] is None and b2_after["partial_planned_finish"] is None, (label, b2_impact)

    verified = load_verified_scenario(case.conn, saved["scenario_ref"])
    _, _, effective_refs = saved_effective_members(verified.saved, verified.rows, verified.origin)
    saved_exec = saved_scenario_execution(verified.saved, verified.rows)
    hist_rows = after_preparation_rows(
        saved_operation_efforts(verified.saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
        current_execution=saved_exec,
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=verified.origin.contexts(verified.rows),
        effective_refs=effective_refs,
    )
    hist_b2 = next(row for row in hist_rows if row["operation_ref"] == b2_ref)
    assert hist_b2["allocation_state"] == "deferred", hist_b2
    assert hist_b2["remaining_quantity"] == 3, hist_b2
    assert hist_b2["requirement_role"] == "not_scheduled", hist_b2
    assert hist_b2["setup_state"] != "already_completed", hist_b2


def test_r8_a1_closed_out_unarranged_voided_withdrawn_and_deleted_blocks_and_freezes_after(trial_case):
    """R8-A1：建稿结案无槽成员在建稿后经公开冲销、撤出、删除链路失效，草稿 GET、普通保存与方案重开均按
    operation_identity_changed 阻断并移出 effective_refs，当前侧冻结为建稿记录且不计入当前汇总。"""
    from tests.workbench.batch_support import delete_batch, withdraw_batch

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]

    v1 = _adopted_version(case, "r8-a1-closed-v1-01", "B1", "B2", start_date="2026-09-09")
    rep_b2 = case.command(
        "create",
        case.task(v1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    assert rep_b2["result"] == "committed", rep_b2
    b2_report = rep_b2["data"]["rows"][0]

    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r8-a1-old-cand-run01", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    assert run is not None
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="r8-a1-trial-draft-01")
    assert draft["validation"]["issues"] == []
    assert draft["scope_complete"] is True and draft["unplanned_operations"] == []
    assert [row["operation_ref"] for row in draft["comparison"]["preparation_common"]["closed_out_operations"]] == [b2_ref]

    # 建稿后公开冲销报工、从正式计划撤出并删除 B2。
    voided = case.command(
        "report_void",
        b2_report["report_ref"],
        {"original_revision_ref": b2_report["revision_ref"], "reason": "冲销后删除", "declared_operator": "班长"},
    )
    assert voided["result"] == "committed", voided
    withdraw_batch(case.conn, "B2")
    delete_batch(case.conn, "B2")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R8-A1 closed-out deleted"},
        reread["write_context"]["write_token"],
        "r8-a1-trial-save-01",
    ))

    expected_frozen = {
        "code": "operation_identity_changed",
        "message": "工序已删除或被替换，当前侧显示建草稿时冻结记录，不计入当前汇总。",
    }
    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        id_issues = [i for i in view["validation"]["issues"] if i["code"] == "operation_identity_changed"]
        assert [i["batch_id"] for i in id_issues] == ["B2"], (label, view["validation"])
        assert view["scope_complete"] is False, label
        b2_unplanned, = view["unplanned_operations"]
        assert b2_unplanned["operation_ref"] == b2_ref, (label, b2_unplanned)
        assert b2_unplanned["reason"]["code"] == "operation_identity_changed", (label, b2_unplanned)
        effort = b2_unplanned["operation_effort"]
        assert effort["counted_in_after"] is False, (label, effort)
        assert effort["frozen_reason"] == expected_frozen, (label, effort)
        assert effort["after"]["requirement_role"] == "completed", (label, effort)
        assert effort["after"]["remaining_quantity"] == 0, (label, effort)
        prep = view["comparison"]["preparation_common"]
        assert prep["closed_out_operations"] == [], (label, prep["closed_out_operations"])
        assert prep["role_totals"]["after"]["completed"]["count"] == 0, (label, prep["role_totals"])
        assert all(b2_ref not in refs for refs in prep["coverage"]["after"].values()), (label, prep["coverage"])


def test_r8_a2_source_completed_voided_before_draft_then_recompleted_unifies_effort_and_role(trial_case):
    """R8-A2（含真实自制与外协完成态链路）：来源候选 B2（自制）与 B3（外协）均已结案（COMPLETED），建稿前冲销后建稿，
    建稿后再重新报齐完工：草稿 GET、普通保存与方案重开均把两道无槽成员统一收口为 completed（自制 0h/already_completed、
    外协 external/空 data_gaps），不再出现 requirement_role='completed' 而 allocation_state='unplanned' 的矛盾。"""

    case = trial_case
    case.batch("B2", quantity=3)
    op_b2 = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,status) VALUES ('S1','外协甲','active')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT1','热处理','external')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT1')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P_EXT','外协件')")
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,status) "
        "VALUES ('P_EXT',1,'EXT1','热处理','external','S1',172800000000,'active')"
    )
    case.batch("B3", part_no="P_EXT", quantity=3)
    op_b3 = case.operation(
        "B3",
        seq=1,
        op_type_id="EXT1",
        op_type_name="热处理",
        source="external",
        setup_us=None,
        unit_us=None,
        machine_id=None,
        operator_id=None,
        supplier_id="S1",
        ext_us=2 * DAY_US,
    )
    case.conn.commit()
    b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b2),)
    ).fetchone()[0]
    b3_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b3),)
    ).fetchone()[0]

    v1 = _adopted_version(case, "r8-a2-recomplete-v1", "B1", "B2", "B3", start_date="2026-09-09")
    rep_b2 = case.command(
        "create",
        case.task(v1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["data"]["rows"][0]
    rep_b3 = case.command(
        "create",
        case.task(v1, op_b3),
        case.external_values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00"),
    )["data"]["rows"][0]

    # 来源候选 09-10：B2 与 B3 均整批结案无槽且来源账为 COMPLETED。
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r8-a2-old-cand-run01", settings=case.settings("B1", "B2", "B3", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    assert run is not None
    cand_ref = run["candidates"][0]["candidate_ref"]

    # 建稿前冲销 B2 与 B3 的完工报工，使两道成为参与试调的无槽成员。
    for rep in (rep_b2, rep_b3):
        voided = case.command(
            "report_void",
            rep["report_ref"],
            {"original_revision_ref": rep["revision_ref"], "reason": "建稿前冲销", "declared_operator": "班长"},
        )
        assert voided["result"] == "committed", voided

    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="r8-a2-trial-draft-01")
    draft_unplanned = {row["operation_ref"]: row for row in draft["unplanned_operations"]}
    assert set(draft_unplanned) == {b2_ref, b3_ref}
    assert draft_unplanned[b2_ref]["operation_effort"]["after"]["allocation_state"] == "unplanned"
    assert draft_unplanned[b2_ref]["operation_effort"]["after"]["state"] == "unavailable"
    assert draft_unplanned[b3_ref]["operation_effort"]["after"]["allocation_state"] == "unplanned"

    # 建稿后在 v1 重新报齐 B2（自制）与 B3（外协）。
    re_b2 = case.command(
        "create",
        case.task(v1, op_b2),
        case.values(
            3,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:30:00",
            effective_processing_hours=2.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    re_b3 = case.command(
        "create",
        case.task(v1, op_b3),
        case.external_values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T11:00:00"),
    )
    assert re_b2["result"] == "committed" and re_b3["result"] == "committed"

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R8-A2 recompleted unarranged"},
        reread["write_context"]["write_token"],
        "r8-a2-trial-save-01",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        ledger = {item["operation_ref"]: item for item in view["operation_effort"]["items"]}
        assert ledger[b2_ref]["requirement_role"] == "completed", (label, ledger[b2_ref])
        assert ledger[b2_ref]["setup_state"] == "already_completed", (label, ledger[b2_ref])
        assert ledger[b2_ref]["remaining_quantity"] == 0 and ledger[b2_ref]["required_standard_hours"] == 0.0
        assert ledger[b2_ref]["data_gaps"] == []
        assert ledger[b3_ref]["requirement_role"] == "completed", (label, ledger[b3_ref])
        assert ledger[b3_ref]["setup_state"] == "external", (label, ledger[b3_ref])
        assert ledger[b3_ref]["remaining_quantity"] == 0 and ledger[b3_ref]["data_gaps"] == []

        unplanned = {row["operation_ref"]: row for row in view["unplanned_operations"]}
        assert set(unplanned) == {b2_ref, b3_ref}, (label, unplanned)
        for ref, exp_setup, exp_state in (
            (b2_ref, "already_completed", "complete"),
            (b3_ref, "external", "not_applicable"),
        ):
            assert unplanned[ref]["reason"]["code"] == "execution_protected", (label, ref, unplanned[ref])
            eff = unplanned[ref]["operation_effort"]
            assert eff["counted_in_after"] is True and eff["frozen_reason"] is None
            after = eff["after"]
            assert after["allocation_state"] == "completed", (label, ref, after)
            assert after["requirement_role"] == "completed", (label, ref, after)
            assert after["setup_state"] == exp_setup, (label, ref, after)
            assert after["state"] == exp_state, (label, ref, after)
            assert after["remaining_quantity"] == 0 and after["data_gaps"] == []

        prep = view["comparison"]["preparation_common"]
        assert prep["closed_out_operations"] == [], (label, prep["closed_out_operations"])
        assert b2_ref in prep["coverage"]["after"]["completed"], (label, prep["coverage"])
        assert b2_ref not in prep["coverage"]["after"]["unplanned"], (label, prep["coverage"])
        assert prep["role_totals"]["after"]["completed"]["count"] == 2, (label, prep["role_totals"])
        assert prep["after"]["unplanned_setup_hours"]["total_count"] == 0, (label, prep["after"])


def test_r9_a1_two_piece_closed_out_unarranged_voided_restores_impact_total_and_unscheduled_delivery(trial_case):
    """R9-A1（同批甲、乙两分件无槽结案后冲销）：B2 含甲、乙两分件在 v1 报齐并于 09-10 候选整批结案无槽，
    建稿后公开冲销两分件完工报工：草稿 GET、普通保存与方案重开三视图均将 B2 的 op_total 恢复为 2、
    当前侧交付 unscheduled_operation_count / ordinary_unscheduled_operation_count 恢复为 2。"""

    case = trial_case
    case.batch("B2", quantity=2)
    op_a = case.operation("B2", seq=1, piece_id="甲", op_code="B2-甲", machine_id="M2", operator_id="O2",
                          setup_us=HOUR_US, unit_us=HOUR_US // 2)
    op_b = case.operation("B2", seq=1, piece_id="乙", op_code="B2-乙", machine_id="M3", operator_id="O3",
                          setup_us=HOUR_US, unit_us=HOUR_US // 2)
    case.conn.commit()
    ref_a = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_a),)
    ).fetchone()[0]
    ref_b = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_b),)
    ).fetchone()[0]

    v1 = _adopted_version(case, "r9-a1-two-piece-v1", "B1", "B2", start_date="2026-09-09")
    rep_a = case.command(
        "create",
        case.task(v1, op_a),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:30:00",
            effective_processing_hours=1.5,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )["data"]["rows"][0]
    rep_b = case.command(
        "create",
        case.task(v1, op_b),
        case.values(
            1,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:30:00",
            effective_processing_hours=1.5,
            actual_machine_ref=case.ref("machine", "M3"),
            actual_operator_ref=case.ref("operator", "O3"),
        ),
    )["data"]["rows"][0]

    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="r9-a1-two-piece-run", settings=case.settings("B1", "B2", start_date="2026-09-10"))["run_ref"],
        admit_claim=nullcontext(True),
    )
    assert run is not None
    draft = create(case, {"base": {"candidate_ref": run["candidates"][0]["candidate_ref"]}}, key="r9-a1-two-piece-draft")
    before_b2 = next(row for row in draft["impacts"] if row["batch_id"] == "B2")
    assert before_b2["op_total"] == 0, before_b2
    assert before_b2["after"]["delivery_source"] == "closed_out_actual", before_b2
    assert before_b2["after"]["unscheduled_operation_count"] == 0, before_b2
    assert {row["operation_ref"] for row in draft["comparison"]["preparation_common"]["closed_out_operations"]} == {
        ref_a, ref_b,
    }

    for rep in (rep_a, rep_b):
        voided = case.command(
            "report_void",
            rep["report_ref"],
            {"original_revision_ref": rep["revision_ref"], "reason": "冲销分件完工", "declared_operator": "班长"},
        )
        assert voided["result"] == "committed", voided

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(
        reread["draft_ref"],
        {"name": "R9-A1 two pieces voided"},
        reread["write_context"]["write_token"],
        "r9-a1-two-piece-save",
    ))

    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        assert view["scope_complete"] is False, label
        assert {item["operation_ref"] for item in view["unplanned_operations"]} == {ref_a, ref_b}, label
        assert view["comparison"]["preparation_common"]["closed_out_operations"] == [], label
        b2_impact = next(row for row in view["impacts"] if row["batch_id"] == "B2")
        assert b2_impact["op_total"] == 2, (label, b2_impact)
        b2_after = b2_impact["after"]
        assert b2_after["delivery_source"] == "planned", (label, b2_after)
        assert b2_after["unscheduled_operation_count"] == 2, (label, b2_after)
        assert b2_after["ordinary_unscheduled_operation_count"] == 2, (label, b2_after)
        assert b2_after["deferred_operation_count"] == 0, (label, b2_after)
        assert b2_after["scheduled_operation_count"] == 0, (label, b2_after)
        assert b2_impact["new_finish_at"] is None and b2_after["partial_planned_finish"] is None, (label, b2_impact)


def _paused_preparation(view, op_ref, label):
    """B1 这道工序的准备：账本项排余下两件，它与卡片明细都是 ``new_schedule``、标准工时 2 小时，卡片时长也按这两件。"""
    task = next(task for task in view["tasks"] if task["operation_ref"] == op_ref)
    ledger = next(item for item in view["operation_effort"]["items"] if item["operation_ref"] == op_ref)
    assert ledger["slot_quantity"] == 2, (label, ledger)
    for value in (ledger, task["operation_effort"]["after"]):
        assert value["requirement_role"] == "new_schedule", (label, value)
        assert value["required_standard_hours"] == pytest.approx(2.0), (label, value)
    assert task["hours"]["total_hours"] == pytest.approx(2.0), (label, task["hours"])
    return task["operation_effort"]


def test_paused_member_withdrawn_and_deleted_keeps_its_creation_preparation(trial_case):
    """B1 三件已报一件、暂停后建稿，全程未手调：建稿时余两件按 ``new_schedule`` 排、标准工时 2 小时。之后取消暂停、冲销
    报工、撤出并删除 B1：草稿重读、普通保存与方案重开的冻结卡仍是建稿时的角色、槽数量与 2 小时，不按冲销后的执行退成
    ``execution``，也不退回来源的 3 小时，且不计当前汇总。"""
    case = trial_case
    batch_command(case, "B1", quantity=3)
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=3)
    case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    v1 = _adopted_version(case, "paused-deleted-v1", "B1", "B2", start_date="2026-09-10")
    op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    reported = case.command("create", case.task(v1, case.op_id), case.values(
        1, actual_start="2026-09-10T08:00:00", actual_end="2026-09-10T09:00:00", effective_processing_hours=1.0))
    assert reported["result"] == "committed", reported
    report = reported["data"]["rows"][0]
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 9, 30))
    paused = progress.register_pause(
        op_ref, {"reason": "暂停让机", "declared_operator": "班长"}, request_key="paused-deleted-pause-01"
    )
    assert paused["result"] == "committed", paused
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="paused-deleted-trial-create")
    assert _paused_preparation(draft, op_ref, "create")["counted_in_after"] is True

    assert progress.cancel_pause(
        op_ref, {"pause_ref": paused["data"]["pause_ref"]}, request_key="paused-deleted-cancel-01"
    )["result"] == "committed"
    voided = case.command("report_void", report["report_ref"], {
        "original_revision_ref": report["revision_ref"], "reason": "误报撤销", "declared_operator": "班长"})
    assert voided["result"] == "committed", voided
    withdraw_batch(case.conn, "B1")
    delete_batch(case.conn, "B1")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "Paused then deleted"},
                                    reread["write_context"]["write_token"], "paused-deleted-trial-save"))
    for label, view in (("draft_get", reread), ("scenario_get", saved)):
        effort = _paused_preparation(view, op_ref, label)
        assert effort["counted_in_after"] is False, (label, effort)
        assert effort["frozen_reason"]["code"] == "operation_identity_changed", (label, effort)
