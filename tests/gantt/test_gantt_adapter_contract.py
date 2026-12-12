"""当前甘特图点击详情与只读行为。"""

import json
from pathlib import Path

from tests._support.gantt_current_js import run_current_js


def test_render_uses_adapter_options_and_keeps_readonly_click_popup() -> None:
    result = run_current_js(r"""
const PlanDetailsUI=h.module('PlanDetailsUI.jsx'), PlanGanttModel=h.module('PlanGanttModel.js'),
  GanttGraph=h.module('GanttGraph.js'), WorkbenchFormat=h.module('WorkbenchFormat.js'),
  RunCandidateModel=h.module('RunCandidateModel.js'), RunCandidateControls=h.module('RunCandidateControls.jsx'),
  PointGanttModel=h.module('PointGanttModel.js'), SegmentLaneModel=h.module('SegmentLaneModel.js'),
  RunBaselineModel=h.module('RunBaselineModel.js'), RunBaselineControls=h.module('RunBaselineControls.jsx'),
  RunCandidateGantt=h.module('RunCandidateGantt.jsx').default, PlanGantt=h.module('PlanGantt.jsx').default,
  PlanWorkspace=h.module('PlanWorkspace.jsx').default,
  SessionQuery=h.module('shared/session/query.js'), WorkbenchPageContext=h.module('WorkbenchPageContext.jsx');
const data=h.fixture(), before=JSON.stringify(data), view=h.gantt(data), task=data.tasks[0];
const bar=view.nodes.find(node=>node.type==='button' && node.props['data-plan-task']===task.task_ref);
bar.props.onClick(); assert.strictEqual(view.selections[0].task,task);
assert.strictEqual(view.selections[0].before,false);
const trials=[], detail=h.render(PlanDetailsUI.TaskDetail,{data,prepared:h.prepare(PlanGanttModel,data),graph:GanttGraph.create(data.gantt_graph),selected:{task,before:false},onSelect:()=>{},
  renderTrial:value=>{trials.push(value);return null;},scope:{},query:'',disabled:false});
const text=h.text(detail);
for (const value of [task.batch_id,task.process_label,'Machine 1','Operator 1',WorkbenchFormat.compactDateTime(task.start),WorkbenchFormat.compactDateTime(task.end)]) assert(text.includes(value),value);
assert(h.walk(detail).some(node=>node.type==='aside' && node.props['aria-label']==='工序详情'));
assert.equal(trials.length,1); assert.equal(trials[0].label,'调整此工序');
assert.deepEqual(trials[0].taskOrigin,{plan_ref:data.plan.plan_ref,operation_ref:task.operation_ref,task_ref:task.task_ref});
assert.strictEqual(JSON.stringify(data),before);
assert.strictEqual(view.queries.length,0);
// 工序详情的滚动位置：从未选中到第一次选中（F5、前进后退、页内返回恢复的焦点）不清零，交给壳层恢复；页内从一道工序换到另一道时回到顶部。
{
  const detailPrepared=h.prepare(PlanGanttModel,data), detailGraph=GanttGraph.create(data.gantt_graph), other=data.tasks[1];
  const detailProps=value=>({data,prepared:detailPrepared,graph:detailGraph,selected:value,onSelect:()=>{},renderTrial:()=>null,scope:{},query:'',disabled:false});
  const inspectorHost=h.mount(PlanDetailsUI.TaskDetail,detailProps(null)); await inspectorHost.settle();
  const aside=()=>h.walk(inspectorHost.tree).find(node=>node.type==='aside'&&node.props['data-wb-scroll-key']==='plan-inspector').dom;
  aside().scrollTop=180;
  inspectorHost.render(detailProps({task,before:false})); await inspectorHost.settle();
  assert.equal(aside().scrollTop,180,'The first selection keeps the inspector scroll the shell restored');
  inspectorHost.render(detailProps({task:other,before:false})); await inspectorHost.settle();
  assert.equal(aside().scrollTop,0,'Switching to another operation starts its detail at the top');
  inspectorHost.unmount();
}
const routeData=h.processFixture();
routeData.tasks[0].piece_id=null; routeData.gantt_graph.nodes[0].piece_id=null;
const sibling={...routeData.gantt_graph.nodes[1],task_ref:h.reference(90),operation_ref:h.reference(91),piece_id:'piece-b',predecessor_operation_refs:[routeData.tasks[0].operation_ref]};
routeData.gantt_graph.nodes.push(sibling);
// 候选工作区每道任务都带本次计算保存的工时需求（facts/candidate_effort.py 经 preparation_projection.project_operation_effort 的键集）：
// 分件新排的自制工序目标 1 件，准备 0.25 小时、加工 0.75 小时，正好是这一小时的安排；归档标准同口径。
const candidateRunRef=h.reference(302), candidateEffort={source:'internal',quantity_basis:'piece',target_quantity:1,execution_quantity_basis:'piece',execution_target_quantity:1,remaining_quantity:1,
  setup_standard_hours:0.25,processing_standard_hours:0.75,required_standard_hours:1,setup_state:'pending',requirement_role:'new_schedule',
  external_cycle_days:null,external_group_id:null,external_merge_mode:null,effort_basis:'runtime_requirement_v1',data_gaps:[],state:'complete',
  allocation_state:'new_schedule',evidence_source:{kind:'run',run_ref:candidateRunRef},
  standard:{basis:'archived_operation_standard',setup_standard_hours:0.25,unit_standard_hours:0.75,target_quantity:1,remaining_quantity:1,standard_total_hours:1,
    state:'complete',reason:null,evidence_source:{kind:'admission',run_ref:candidateRunRef}}};
// 候选任务按后端真实形状（core/services/workbench/facts/candidate_tasks.py 的 _task_dto_base）：批次、设备、人员都带永久编号与归档名称。
const selected=routeData.tasks[1], candidateTask={...selected,row_ref:selected.task_ref,batch_ref:h.reference(410),batch_label:selected.batch_id,part_label:'法兰盘',retention_reason:'none',
  due_date:'2026-05-15',due_state:'specified',due_issue:null,
  machine:{ref:selected.machine_ref,label:'Machine 1'},operator:{ref:selected.operator_ref,label:'Operator 1'},
  occupied_machine_refs:[selected.machine_ref],occupied_operator_refs:[selected.operator_ref],occupied_segments:[],
  data_gaps:[],source:'internal',supplier:null,execution_at_generation:null,operation_effort:candidateEffort};
// 原安排段按后端真实形状（core/services/workbench/facts/candidate_baseline.py 的 segment）：区间、资源、来源与实占，
// 没有候选独有的字段（保留原因、缺口列表、批次与执行快照等）。
const baselineSegment=(side,rowRef)=>({row_ref:rowRef,start:side.start,end:side.end,
  elapsed_hours:(PointGanttModel.instant(side.end)-PointGanttModel.instant(side.start))/3600000,
  machine:side.machine,operator:side.operator,source:side.source,supplier:side.supplier,effective_processing_hours:null,
  occupied_machine_refs:side.occupied_machine_refs,occupied_operator_refs:side.occupied_operator_refs,occupied_segments:side.occupied_segments});
// 比较行按后端真实三层（core/models/workbench_run_baseline.py 的 RunBaselineComparison.to_dict）：外层是工序标签、状态、差异与缺口，不展开整条候选任务；
// 候选一侧按 core/services/workbench/run/candidate_baseline.py 的 candidate_interval 投影：原安排段的字段之外带保留原因与自己的缺口列表。
const candidateSide=task=>({...baselineSegment(task,task.row_ref),retention_reason:task.retention_reason,data_gaps:task.data_gaps});
// 同一道工序两侧都在是可对照（matched）行：task 给外层工序标签，candidate、baseline 是两侧段的来源（这里两侧起止相同），changed 列出两侧占用不同的资源种类。
const matchedRow=(task,candidate,baseline,changed=[])=>({operation_ref:task.operation_ref,row_ref:candidate.row_ref,batch_ref:task.batch_ref,batch_label:task.batch_label,
  part_label:task.part_label,piece_id:task.piece_id,sequence:task.sequence,process_label:task.process_label,execution_at_generation:task.execution_at_generation,
  data_gaps:task.data_gaps,status:'matched',comparison_available:true,candidate:candidateSide(candidate),baseline_segment:baseline,
  delta:{start_hours:0,end_hours:0,elapsed_hours:0,machine_changed:changed.includes('machine'),operator_changed:changed.includes('operator'),supplier_changed:false,effective_processing_hours:null}});
// 候选甘特读取总带 time_scope（没有查看窗时起止为 null）。
const candidateScope={range_start:null,range_end:null,time_basis:'factory_local'};
for (const candidate of [false,true]) {
  let collapsed=0;
  const candidateData={tasks:[candidateTask],unplanned_operations:[],gantt_graph:routeData.gantt_graph,time_scope:candidateScope};
  const props=candidate?{data:candidateData,prepared:h.prepare(RunCandidateModel,candidateData),task:candidateTask,onClose:()=>assert.fail('Collapse must retain selection')}:
    {data:routeData,prepared:h.prepare(PlanGanttModel,routeData),graph:GanttGraph.create(routeData.gantt_graph),selected:{task:selected,before:false},onSelect:()=>assert.fail('Collapse must retain selection'),renderTrial:()=>null};
  const panel=h.render(candidate?RunCandidateControls.Detail:PlanDetailsUI.TaskDetail,
    {...props,onCollapse:()=>collapsed++,onRelated:()=>{}});
  const nodes=h.walk(panel), body=nodes.find(node=>node.props.className==='wb-gantt-detail-body');
  assert(body && !h.walk(body).some(node=>node.props.className==='wb-gantt-detail-header'),'The fixed header stays outside the scrolling body');
  nodes.find(node=>node.type==='button'&&h.text(node)==='收起详情').props.onClick({currentTarget:{}});
  assert.equal(collapsed,1);
  const groups=nodes.filter(node=>node.type==='details'&&node.props.className==='gantt-route-group');
  assert(groups.find(node=>h.text(node).includes('共同工序')).props.open);
  assert(groups.find(node=>h.text(node).includes('分件 piece-a')).props.open);
  assert(!groups.find(node=>h.text(node).includes('分件 piece-b')).props.open);
  assert(!nodes.some(node=>node.type==='summary'&&h.text(node)==='原安排对照'),'No empty comparison block without a baseline');
  assert(nodes.filter(node=>node.type==='details'&&node.props.className==='wb-gantt-detail-section').every(node=>!node.props.open));
  if (!candidate) assert(h.text(panel).includes('本工序目标量原计划未记录应做数量'), 'Missing quantity explains its captured source without opening another section');
}
const zeroTask={...task,quantity:0,batch_quantity:3,quantity_reason:null,quantity_basis:'run_admission'};
const zeroData={...data,tasks:data.tasks.map(row=>row.task_ref===zeroTask.task_ref?zeroTask:row)};
const zeroDetail=h.render(PlanDetailsUI.TaskDetail,{data:zeroData,prepared:h.prepare(PlanGanttModel,zeroData),graph:GanttGraph.create(zeroData.gantt_graph),selected:{task:zeroTask,before:false},onSelect:()=>{},renderTrial:()=>null,onCollapse:()=>{}});
assert(h.text(zeroDetail).includes('本工序目标量0.00'),'A recorded zero must remain a quantity');
const minOverdueFields = ['failed_ops', 'overdue_count', 'weighted_tardiness_hours', 'total_tardiness_hours', 'makespan_hours', 'changeover_count'];
const businessFields={representative_objectives:['min_overdue'],evaluations:{min_overdue:{field_order:minOverdueFields,score:minOverdueFields.map(()=>0),
    scoring_scope:{scheduled_operation_count:0,complete_batch_count:0,objective_scope:'all_batches',components_known:true,is_complete:true}}},
  origin:{search_objective:'min_overdue',phase:'construct',origin:'greedy',dispatch_mode:null,dispatch_rule:null,strategy:'priority_first',repair_decision:null},
  first_found_elapsed_ms:1,search_evidence_ref:{run_ref:h.reference(302),source_event_id:null}};
const candidateAlgorithm={mode:'greedy',mode_label:'快速计算',strategy:'priority_first',strategy_label:'优先级优先',...businessFields,
  primary_objective:'min_overdue',target_objectives:['min_overdue','min_tardiness','min_changeover']};
const candidateBlocked=[{code:'candidate_adoption_preview_required',message:'正式采用前，请先检查完整候选方案。'},
  {code:'candidate_draft_not_connected',message:'调整候选方案需先新增试调草稿。'},
  {code:'candidate_execution_write_not_connected',message:'正式采用方案后，才能按计划报工。'}];
const generation=h.render(RunCandidateControls.Generation,{data:{
  candidate:{candidate_ref:h.reference(301),run_ref:h.reference(302),label:'候选A',status:'completed',task_count:0,completeness:'complete',
    metrics:{},...businessFields},
  generation:{run_ref:h.reference(302),accepted_at:'2026-05-11T07:00:00',finished_at:'2026-05-11T07:01:00',
    metadata_basis:'captured_at_run_admission',execution_basis:'captured_at_run_admission',
    input:{start_date:'2026-05-11',end_date:'2026-05-12',ready_check:false,missing_resource_policy:'exclude',completed_policy:'preserve_actuals',
      material_strategy:'strict',time_budget_seconds:10},
    algorithm:candidateAlgorithm,
    baseline:{baseline_ref:null,version:null,kind:'admission_official',captured_at:'2026-05-11T07:00:00',captured_task_count:0}},
  blocked_reasons:candidateBlocked
}});
const generationFacts=h.walk(generation).filter(node=>node.type==='dd').map(node=>h.text(node));
assert(generationFacts.includes('快速计算 · 优先级优先') && generationFacts.includes('10 秒'),'The saved computing mode and total budget read their admitted values');
assert(generationFacts.some(text=>text.startsWith('保留开工和完工记录')),'The saved completed_policy reads the shared execution-record wording');
assert(!h.walk(generation).some(node=>node.type==='dt'&&h.text(node)==='实际工时 / 成本'),'Candidate metrics must not invent an unavailable actual-hours/cost metric');
const candidateLayout=value=>{const M=RunCandidateModel,B=RunBaselineModel,facts=M.prepare(value),candidate=M.selectPrepared(M.groupPrepared(facts,'machine',null),'',null);
  return B.layoutPrepared(B.selectPrepared(candidate,B.groupPrepared(B.prepare(null),'machine',null,facts.range),'',null,false));};
const formalData={tasks:[candidateTask],unplanned_operations:[],task_span:{start:candidateTask.start,end:candidateTask.end},time_scope:candidateScope,
  candidate:{candidate_ref:h.reference(405),label:'受理时正式计划 v1'},generation:{algorithm:null,baseline:{version:1}},
  reference:{kind:'admission_official',label:'受理时正式计划 v1'},gantt_graph:routeData.gantt_graph,delivery_risks:{items:[]},task_count:1};
const emptyBaseline={enabled:false,result:null,retainedResult:null,error:null,busy:false,toggle(){},retry(){}};
const emptyBaselineProps={canCompare:false,changedOps:new Set(),baseline:emptyBaseline,changedOnly:false,onChangedOnlyChange:()=>{},onBaselineSelect:()=>{},selectedSegment:null,baselineSelected:null,locateRequest:null,onConsumeLocate:()=>{},expanded:false,onToggleExpanded:()=>{}};
const formalGantt=h.render(RunCandidateGantt,{data:formalData,prepared:h.prepare(RunCandidateModel,formalData),query:'',selected:candidateTask,...emptyBaselineProps,onQuery:()=>{},onSelect:()=>{},subject:'正式计划'});
assert(h.text(formalGantt).includes('正式归档'));
assert(!h.text(formalGantt).includes('算法排产结果'),'The official archive does not claim a newly computed algorithm result');
const focusedTask={...candidateTask,machine:{ref:h.reference(501),label:'Focus Machine'},operator:{ref:h.reference(502),label:'Focus Operator'},
  occupied_machine_refs:[h.reference(501)],occupied_operator_refs:[h.reference(502)],occupied_segments:[]},
  otherResource={...candidateTask,row_ref:h.reference(503),machine:{ref:h.reference(504),label:'Other Machine'},operator:{ref:h.reference(505),label:'Other Operator'},
  occupied_machine_refs:[h.reference(504)],occupied_operator_refs:[h.reference(505)],occupied_segments:[]};
const focusedData={...formalData,tasks:[focusedTask,otherResource],task_count:2}, sourceBefore=JSON.stringify(focusedData);
for (const kind of ['machine','operator']) {
  const focusedGantt=h.render(RunCandidateGantt,{data:focusedData,prepared:h.prepare(RunCandidateModel,focusedData),query:'',selected:null,...emptyBaselineProps,onQuery:()=>{},onSelect:()=>{},resourceFocus:{kind,ref:focusedTask[kind].ref},subject:'正式计划'});
  const lanes=h.walk(focusedGantt).filter(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
  assert.equal(lanes.length,1,'A resource drill renders only the requested actual resource');
  assert.equal(lanes[0].props['data-item-count'],1); assert(lanes[0].props['aria-label'].includes(focusedTask[kind].label));
}
// 入口资源收窄的画板定位每次入口只消费一次：滚到过资源行之后，用户在画板里滚动，同一候选原地刷新（新的一份读取结果）不再把画板拉回资源行。
{
  const focusProps={data:focusedData,prepared:h.prepare(RunCandidateModel,focusedData),query:'',selected:null,...emptyBaselineProps,onQuery:()=>{},onSelect:()=>{},
    resourceFocus:{kind:'machine',ref:focusedTask.machine.ref},subject:'正式计划'};
  const focusHost=h.mount(RunCandidateGantt,focusProps); await focusHost.settle();
  const focusBoard=()=>h.walk(focusHost.tree).find(node=>node.props['data-candidate-gantt-scroll']);
  const scrolled=focusBoard(); scrolled.dom.scrollTop=300; scrolled.props.onScroll({currentTarget:scrolled.dom}); await focusHost.settle();
  const refreshed={...focusedData};
  focusHost.render({...focusProps,data:refreshed,prepared:h.prepare(RunCandidateModel,refreshed)}); await focusHost.settle();
  assert.equal(focusBoard().dom.scrollTop,300,'An in-place refresh keeps the board where the user scrolled after the resource focus was consumed');
  focusHost.unmount();
}
// R10 MAJOR 2 前端：多段实绩任务在候选与原安排对照叠层中均按 occupied_segments 分段入泳道，钻取第二段设备/人员精准生成并定位目标泳道。
{
  const m1={ref:h.reference(511),label:'First Machine'}, m2={ref:h.reference(512),label:'Second Machine'};
  const o1={ref:h.reference(513),label:'First Operator'}, o2={ref:h.reference(514),label:'Second Operator'};
  const seg1={start:'2026-05-11T08:00:00',end:'2026-05-11T09:00:00',machine:m1,operator:o1};
  const seg2={start:'2026-05-11T09:00:00',end:'2026-05-11T10:00:00',machine:m2,operator:o2};
  // 多段实占来自排产时已完工的分段报工：任务带着生成时的完工执行快照；无实占段的工序对应生成时未报工快照。
  const completedAtGeneration={target_quantity:3,known_completed_quantity:3,remaining_quantity:0,execution_state:'complete',data_quality:'complete',target_basis:'batch',
    first_actual_start:seg1.start,confirmed_finish:seg2.end,unknown_record_count:0,records_complete:true,quantity_complete:true,completion_basis:'complete_reports'};
  const unreportedAtGeneration={...completedAtGeneration,known_completed_quantity:0,remaining_quantity:3,execution_state:'unreported',
    first_actual_start:null,confirmed_finish:null,completion_basis:null};
  const multiSegTask={...candidateTask,row_ref:h.reference(515),piece_id:null,quantity:3,batch_quantity:3,quantity_reason:null,quantity_basis:'batch',
    start:seg1.start,end:seg2.end,machine:m1,operator:o1,
    occupied_machine_refs:[m1.ref,m2.ref],occupied_operator_refs:[o1.ref,o2.ref],occupied_segments:[seg1,seg2],execution_at_generation:completedAtGeneration};
  const multiData={...formalData,tasks:[multiSegTask,otherResource],task_count:2,task_span:{start:seg1.start,end:seg2.end}};
  for (const [kind,target] of [['machine',m2],['operator',o2]]) {
    const focus={kind,ref:target.ref};
    const drilled=h.render(RunCandidateGantt,{data:multiData,prepared:h.prepare(RunCandidateModel,multiData),query:'',selected:null,...emptyBaselineProps,onQuery:()=>{},onSelect:()=>{},resourceFocus:focus,subject:'正式计划'});
    const lanes=h.walk(drilled).filter(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
    assert.equal(lanes.length,1,'Multi-segment drill renders only the target segment lane');
    assert.equal(lanes[0].props['data-item-count'],1); assert(lanes[0].props['aria-label'].includes(target.label));
    const prepared=RunCandidateModel.prepare(multiData);
    const selected=RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(prepared,kind,focus),'',null);
    assert.deepEqual(Array.from(selected.groups.keys()),[target.ref]);
    const bar=selected.groups.get(target.ref).normal[0][0];
    assert.strictEqual(bar.task,multiSegTask);
    assert.equal(bar.start,PointGanttModel.instant(seg2.start)); assert.equal(bar.end,PointGanttModel.instant(seg2.end));
    const baselinePrepared=RunBaselineModel.prepare({comparisons:[matchedRow(multiSegTask,multiSegTask,baselineSegment(multiSegTask,h.reference(516)))]});
    const baselineGrouped=RunBaselineModel.groupPrepared(baselinePrepared,kind,focus,prepared.range);
    assert.deepEqual(Array.from(baselineGrouped.groups.keys()),[target.ref]);
    assert.equal(baselineGrouped.groups.get(target.ref).before.length,1);
    assert.equal(baselineGrouped.groups.get(target.ref).before[0].start,PointGanttModel.instant(seg2.start));
    assert.equal(baselineGrouped.groups.get(target.ref).before[0].end,PointGanttModel.instant(seg2.end));
    // R11 MAJOR 2：第二段悬停文案按实际分段展示资源与起止，搜索第二段设备/人员名可命中候选与原安排对照。
    const segTitle=RunCandidateModel.title(multiSegTask,1);
    assert(segTitle.includes('第 2 / 2 段实占')&&segTitle.includes('Second Machine')&&segTitle.includes('Second Operator')&&segTitle.includes('09:00')&&!segTitle.includes('设备：First Machine'),segTitle);
    const baselineSegTitle=RunBaselineModel.title(baselineGrouped.groups.get(target.ref).before[0]);
    assert(baselineSegTitle.includes('Second Machine')&&baselineSegTitle.includes('Second Operator')&&baselineSegTitle.includes('09:00')&&!baselineSegTitle.includes('设备：First Machine'),baselineSegTitle);
    // 资源筛选只决定原安排画不画在当前资源上：原在 First Machine、候选在 Second Machine 的可对照行仍保留真实原安排。
    // 两侧都没有实占段：生成时这道工序未报工。
    const movedOriginal={...multiSegTask,machine:m1,operator:o1,occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref],occupied_segments:[],execution_at_generation:unreportedAtGeneration};
    const movedBaseline=baselineSegment(movedOriginal,h.reference(519));
    const moved=kind==='machine'?{machine:m2,operator:o1,occupied_machine_refs:[m2.ref],occupied_operator_refs:[o1.ref]}:{machine:m1,operator:o2,occupied_machine_refs:[m1.ref],occupied_operator_refs:[o2.ref]};
    const movedComparison=matchedRow(movedOriginal,{...movedOriginal,...moved},movedBaseline,[kind]);
    const movedGrouped=RunBaselineModel.groupPrepared(RunBaselineModel.prepare({comparisons:[movedComparison]}),kind,focus,prepared.range);
    assert.strictEqual(movedGrouped.comparisons[0].comparison.baseline_segment,movedBaseline,'The focused resource filter keeps the matched original arrangement');
    assert.equal(movedGrouped.groups.size,0,'The original on the other resource is not drawn on the focused canvas');
    // 聚焦资源时对照列表只列至少一侧占用这台资源的工序：原安排在目标上、新安排移走的同样保留；两侧都在别处的不列出。
    const movedAway=matchedRow({...movedOriginal,operation_ref:h.reference(520)},{...movedOriginal,row_ref:h.reference(521)},
      baselineSegment({...movedOriginal,...moved},h.reference(522)),[kind]);
    const unrelated=matchedRow({...otherResource,operation_ref:h.reference(523)},otherResource,baselineSegment(otherResource,h.reference(524)));
    const focusedFacts=RunBaselineModel.prepare({comparisons:[movedComparison,movedAway,unrelated]});
    const focusedGrouped=RunBaselineModel.groupPrepared(focusedFacts,kind,focus,prepared.range);
    assert.deepEqual(focusedGrouped.comparisons.map(entry=>entry.comparison),[movedComparison,movedAway],'Unrelated operations on other resources leave the focused comparison list');
    assert.deepEqual(Array.from(focusedGrouped.groups.keys()),[target.ref]); assert.strictEqual(focusedGrouped.groups.get(target.ref).before[0].comparison,movedAway);
    assert.equal(RunBaselineModel.groupPrepared(focusedFacts,kind,null,prepared.range).comparisons.length,3,'Without a focus every comparison stays listed');
    assert.deepEqual(RunCandidateModel.matching(prepared,'second machine',null),[multiSegTask]);
    assert.deepEqual(RunCandidateModel.matching(prepared,'second operator',null),[multiSegTask]);
    const searchedBaseline=RunBaselineModel.selectPrepared(selected,RunBaselineModel.groupPrepared(baselinePrepared,kind,null,prepared.range),'second operator',null,true);
    assert.equal(searchedBaseline.comparisons.length,1);
  }
  // 右侧详情与悬停文案同一语义：选中第 2 段时写出这一段的序号、起止、设备人员与它们的永久编号，并保留整道起止。
  {
    const detail=segmentIndex=>h.render(RunCandidateControls.Detail,{data:multiData,prepared:h.prepare(RunCandidateModel,multiData),task:multiSegTask,
      segmentIndex,onClose:()=>{},onRelated:()=>{}});
    const fact=(tree,key)=>{ const pair=h.walk(tree).find(node=>node.type==='div'&&node.children.length===2&&node.children[0].type==='dt'&&h.text(node.children[0])===key); return pair&&h.text(pair.children[1]); };
    const segmentTree=detail(1);
    assert.equal(fact(segmentTree,'实占段'),'第 2 / 2 段');
    assert.equal(fact(segmentTree,'本段开始'),RunCandidateModel.timeLabel(seg2.start)); assert.equal(fact(segmentTree,'本段结束'),RunCandidateModel.timeLabel(seg2.end));
    assert.equal(fact(segmentTree,'本段设备'),'Second Machine'); assert.equal(fact(segmentTree,'本段人员'),'Second Operator');
    assert.equal(fact(segmentTree,'整道开始'),RunCandidateModel.timeLabel(seg1.start)); assert.equal(fact(segmentTree,'整道结束'),RunCandidateModel.timeLabel(seg2.end));
    for (const value of [m2.ref,o2.ref]) assert(h.walk(segmentTree).some(node=>node.type==='code'&&h.text(node)===value),'The segment resource refs stay inspectable');
    const wholeTree=detail(null);
    assert.equal(fact(wholeTree,'实占段'),undefined); assert.equal(fact(wholeTree,'开始'),RunCandidateModel.timeLabel(seg1.start));
    assert(!h.walk(wholeTree).some(node=>node.type==='code'&&h.text(node)===o2.ref),'The whole operation lists only its own resource refs');
  }
  // R11 MAJOR 2：同设备两段按查看时间窗只画与窗相交的那一段（另一段不上轴），且泳道内键盘 ArrowRight/ArrowLeft 可逐段切换。
  const sameSeg1={start:'2026-05-11T08:00:00',end:'2026-05-11T09:00:00',machine:m1,operator:o1};
  const sameSeg2={start:'2026-05-11T09:00:00',end:'2026-05-11T10:00:00',machine:m1,operator:o2};
  const sameMachineTask={...multiSegTask,row_ref:h.reference(517),occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref,o2.ref],occupied_segments:[sameSeg1,sameSeg2]};
  const sameBaseRowRef=h.reference(518);
  for (const [scopeStart,scopeEnd,shown] of [[sameSeg1.start,sameSeg1.end,0],[sameSeg2.start,sameSeg2.end,1]]) {
    const scopedData={...formalData,tasks:[sameMachineTask],task_count:1,task_span:{start:sameSeg1.start,end:sameSeg2.end},time_scope:{range_start:scopeStart,range_end:scopeEnd}};
    const scopedFacts=RunCandidateModel.prepare(scopedData);
    const scopedCand=RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(scopedFacts,'machine',null),'',null);
    const scopedBase=RunBaselineModel.groupPrepared(RunBaselineModel.prepare({comparisons:[matchedRow(sameMachineTask,sameMachineTask,baselineSegment(sameMachineTask,sameBaseRowRef))]}),'machine',null,scopedFacts.range);
    const scopedLayout=RunBaselineModel.layoutPrepared(RunBaselineModel.selectPrepared(scopedCand,scopedBase,'',null,true),800);
    assert.deepEqual([scopedLayout.start,scopedLayout.end],[PointGanttModel.instant(scopeStart),PointGanttModel.instant(scopeEnd)],'The explicit window locks the axis');
    // 整道身份与这一段的身份落在窗内那一段上，窗外的另一段在候选与原安排两侧都不上轴。
    const located=key=>{const location=scopedLayout.barLocations.get(key);return location?location.item.segIndex:'off-axis';};
    for (const baseline of [false,true]) {
      const ref=baseline?sameBaseRowRef:sameMachineTask.row_ref;
      assert.deepEqual([null,0,1].map(segIndex=>located(SegmentLaneModel.barKey(ref,segIndex,baseline))),[shown,shown?'off-axis':0,shown?1:'off-axis']);
    }
  }
  const sameLaneData={...formalData,tasks:[sameMachineTask],task_count:1,task_span:{start:sameSeg1.start,end:sameSeg2.end}};
  // 键盘切段、读屏说明、定位按钮、L 键与 4 倍缩放横向滚动都读父层保存的同一对（所选安排行，实占段序号）；甘特条自己不留光标。
  const segmentPicks=[], sameProps={data:sameLaneData,prepared:h.prepare(RunCandidateModel,sameLaneData),query:'',selected:sameMachineTask,...emptyBaselineProps,selectedSegment:0,onQuery:()=>{},
    onSelect:(task,segment)=>segmentPicks.push([task&&task.row_ref,segment]),subject:'正式计划'};
  const SameHost=props=>{
    const [locateRequest,setLocateRequest]=h.runtime.React.useState(null);
    const seqRef=h.runtime.React.useRef(0);
    return h.runtime.React.createElement(RunCandidateGantt,{
      ...props,
      locateRequest,
      onConsumeLocate:seq=>setLocateRequest(prev=>(prev&&prev.seq===seq?null:prev)),
      onLocateCandidate:(rowRef,segIndex)=>{ seqRef.current+=1; setLocateRequest({side:'candidate',rowRef,segIndex,revealPage:true,crossPage:false,seq:seqRef.current}); },
    });
  };
  const mountedSame=h.mount(SameHost,sameProps); await mountedSame.settle();
  const sameLane=()=>h.walk(mountedSame.tree).find(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
  const laneText=()=>sameLane().props['aria-label'], laneKey=key=>sameLane().props.onKeyDown({key,preventDefault:()=>{}});
  assert(laneText().includes('第 1 / 2 段实占')&&laneText().includes('First Operator'),laneText());
  // 同一道工序两段落在同一台设备：画两条段条（data-item-count），泳道标题与读屏都只算一道安排。
  assert.equal(sameLane().props['data-item-count'],2); assert(laneText().includes('，1 道安排'),laneText());
  assert(h.text(h.walk(mountedSame.tree).find(node=>node.props.className==='rc-lane-label')).endsWith('· 1 道'),'The candidate lane heading counts the operation once');
  laneKey('ArrowRight'); await mountedSame.settle();
  assert.equal(segmentPicks.length,0,'ArrowRight moves the keyboard cursor without triggering onSelect');
  assert(laneText().includes('第 2 / 2 段实占')&&laneText().includes('Second Operator'),laneText());
  laneKey('Enter'); assert.deepEqual(segmentPicks.at(-1),[sameMachineTask.row_ref,1],'Enter activates the focused second segment');
  mountedSame.render({...sameProps,selectedSegment:1}); await mountedSame.settle();
  assert(laneText().includes('第 2 / 2 段实占')&&laneText().includes('Second Operator'),laneText());
  laneKey('ArrowLeft'); await mountedSame.settle();
  assert(laneText().includes('第 1 / 2 段实占')&&laneText().includes('First Operator'),laneText());
  laneKey('Enter'); assert.deepEqual(segmentPicks.at(-1),[sameMachineTask.row_ref,0],'Enter activates the focused first segment');
  laneKey('End'); await mountedSame.settle();
  laneKey('Enter'); assert.deepEqual(segmentPicks.at(-1),[sameMachineTask.row_ref,1]);
  const sameSection=()=>h.walk(mountedSame.tree).find(node=>node.type==='section'&&node.props['aria-label']==='正式计划甘特图');
  const sameScroll=()=>h.walk(mountedSame.tree).find(node=>node.props['data-candidate-gantt-scroll']).dom;
  const sectionKey=key=>sameSection().props.onKeyDown({key,target:{closest:()=>null},preventDefault:()=>{},defaultPrevented:false});
  const locateButton=()=>h.walk(mountedSame.tree).find(node=>node.type==='button'&&node.props['aria-label']==='定位选中正式计划任务');
  assert.equal(sameScroll().scrollLeft,0); assert.equal(locateButton().props.disabled,false,'A selected segment can be located');
  sectionKey('+'); await mountedSame.settle();
  // 2 倍缩放保持视口中心时刻（09:00）：1200px 轨道居中 scrollLeft=300，第二段 [600, 1200) 已在视口 [300, 900) 内；
  assert.equal(sameScroll().scrollLeft,300,'At 2x zoom viewport preserves center time so the second segment stays in view');
  // 若视口滚回 0（第二段起点恰在右边界 600，画布按半开区间不绘它），切换选中到第二段按绘条同口径居中滚入视口。
  sameScroll().scrollLeft=0;
  mountedSame.render({...sameProps,selectedSegment:0}); await mountedSame.settle();
  mountedSame.render({...sameProps,selectedSegment:1}); await mountedSame.settle();
  assert.equal(sameScroll().scrollLeft,600,'At 2x zoom the selected segment starting on the right edge scrolls into view');
  sectionKey('+'); await mountedSame.settle();
  const zoomed=sameScroll().scrollLeft;
  assert(zoomed>0,'At 4x zoom the selected second segment scrolls into the horizontal viewport instead of staying at 0');
  mountedSame.render({...sameProps,selectedSegment:1}); await mountedSame.settle();
  assert.equal(sameScroll().scrollLeft,zoomed,'Re-rendering a visible selection keeps the horizontal position');
  sectionKey('l'); assert(sameScroll().scrollLeft>0,'The L key centres the selected segment, never resetting to 0');
  // 批次视图整道一条：所选第 2 段投影到这一条（高亮、读屏写出这一段、可定位），切换视图不改父层保存的段序号。
  const picksBefore=segmentPicks.length, modeButton=label=>h.walk(mountedSame.tree).find(node=>node.type==='button'&&h.text(node)===label);
  modeButton('批次').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedSame.settle();
  assert.equal(sameLane().props['data-item-count'],1,'The batch lane draws one whole bar');
  assert(laneText().includes('第 2 / 2 段实占')&&laneText().includes('Second Operator'),laneText());
  assert.equal(locateButton().props.disabled,false,'The projected segment locates the whole bar');
  modeButton('设备').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedSame.settle();
  assert.equal(segmentPicks.length,picksBefore,'Switching views keeps the selected segment');
  assert(laneText().includes('第 2 / 2 段实占'),laneText());
  modeButton('批次').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedSame.settle();
  laneKey('Enter'); assert.deepEqual(segmentPicks.at(-1),[sameMachineTask.row_ref,null],'Choosing the whole bar in the batch view selects the whole operation');
  mountedSame.unmount();
  // 原安排逐段详情一段一行（容器高度按行数），与甘特叠层读同一份选中：选中某段只标这一段，选中整道工序（含从对照列表选中）标全部。
  const baselineSide=baselineSegment(sameMachineTask,h.reference(530));
  // 候选与原安排同一道工序：按 RunBaselineComparison.to_dict 的真实产出是一条可对照（matched）行，两边实占的设备人员相同；
  // 排产时这道工序已按分段报工完工，带完工执行快照，并如实标出排产时已开工。
  const baselineComparison={operation_ref:sameMachineTask.operation_ref,row_ref:sameMachineTask.row_ref,batch_ref:sameMachineTask.batch_ref,batch_label:'B1',part_label:sameMachineTask.part_label,piece_id:sameMachineTask.piece_id,sequence:20,process_label:'半精车',
    status:'matched',candidate:candidateSide(sameMachineTask),baseline_segment:baselineSide,comparison_available:true,
    delta:{start_hours:0,end_hours:0,elapsed_hours:0,machine_changed:false,operator_changed:false,supplier_changed:false,effective_processing_hours:null},
    execution_at_generation:completedAtGeneration,execution_affected:true,
    reasons:[{code:'execution_affected',message:'排产时此工序已开工或数量不明。'}],data_gaps:[]};
  // 新增安排：候选任务 addedTask 只在候选一侧，比较行的候选段是它的区间投影。
  // 没有实占段的工序只占自己安排的设备和人员（candidate_tasks.py 的 _occupied_details_from_tuples）。
  const addedTask={...sameMachineTask,row_ref:h.reference(532),operation_ref:h.reference(531),sequence:30,process_label:'精磨',
    start:'2026-05-11T10:00:00',end:'2026-05-11T11:00:00',occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref],occupied_segments:[],execution_at_generation:unreportedAtGeneration};
  const addedComparison={operation_ref:addedTask.operation_ref,row_ref:addedTask.row_ref,batch_ref:sameMachineTask.batch_ref,batch_label:'B1',part_label:sameMachineTask.part_label,piece_id:sameMachineTask.piece_id,sequence:30,process_label:'精磨',
    status:'newly_scheduled',candidate:candidateSide(addedTask),
    baseline_segment:null,comparison_available:false,
    delta:{start_hours:null,end_hours:null,elapsed_hours:null,machine_changed:null,operator_changed:null,supplier_changed:null,effective_processing_hours:null},
    execution_at_generation:unreportedAtGeneration,execution_affected:false,reasons:[],data_gaps:[]};
  const panelProps={state:{enabled:true,busy:false,error:null,result:{data:{generation:{accepted_at:'2026-05-11T10:00:00'},baseline:{captured_task_count:1,reason:null},
    execution_affected_count:1,data_gaps:[]},warnings:[]}},rows:[baselineComparison],workspace:{tasks:[]},onChoose:()=>{}};
  for (const [chosen,current] of [[{comparison:baselineComparison,segment:baselineSide,segIndex:1},[false,true]],
    [{comparison:baselineComparison,segment:baselineSide,segIndex:null},[true,true]]]) {
    const panel=h.mount(RunBaselineControls.Panel,{...panelProps,chosen}); await panel.settle();
    assert(h.text(panel.tree).includes('1 道原安排'),'Baseline panel counts original arrangements by operation');
    const region=h.walk(panel.tree).find(node=>node.props['data-baseline-segments']), rows=h.walk(region).filter(node=>node.props['data-baseline-segment']);
    assert.deepEqual(rows.map(node=>node.props['data-baseline-segment']),[0,1].map(index=>SegmentLaneModel.barKey(baselineSide.row_ref,index)));
    assert.equal(h.walk(region).find(node=>node.props.style&&node.props.style.minWidth===510).props.style.height,rows.length*76);
    assert.deepEqual(rows.map(node=>node.props['aria-current']==='true'),current);
    assert(h.text(rows[1]).includes('第 2 / 2 段实占')&&h.text(rows[1]).includes('Second Operator'),h.text(rows[1]));
    panel.unmount();
  }
  // 原安排泳道与候选泳道读同一份选中：键盘选中原安排某段后读屏说明写出这一段（含段序号），批次视图整道一条时写出投影到这一条上的所选段；
  // 从对照列表点击统一为选中整道工序（有原安排时点亮画布、启用定位并标全部分段；无原安排时打开详情且定位保持禁用）。
  {
    const compareTasks=[sameMachineTask,addedTask];
    const compareGraph={state:'available',reason:null,scope:'full_candidate',
      nodes:compareTasks.map((task,index)=>({task_ref:task.row_ref,operation_ref:task.operation_ref,batch_id:'B1',piece_id:task.piece_id,sequence:task.sequence,process_label:task.process_label,
        start:task.start,end:task.end,predecessor_operation_refs:index?[compareTasks[index-1].operation_ref]:[]})),
      critical_task_refs:compareTasks.map(task=>task.row_ref),
      critical_edges:[{from_task_ref:sameMachineTask.row_ref,to_task_ref:addedTask.row_ref,edge_type:'process'}]};
    const compareBusinessFields={...businessFields,evaluations:{min_overdue:{field_order:minOverdueFields,score:[0,0,0,0,3,0],
      scoring_scope:{scheduled_operation_count:2,complete_batch_count:1,objective_scope:'all_batches',components_known:true,is_complete:true}}}};
    const compareData={
      candidate:{candidate_ref:h.reference(534),run_ref:h.reference(302),label:'候选对照',status:'completed',task_count:2,completeness:'complete',
        metrics:{},...compareBusinessFields},
      generation:{run_ref:h.reference(302),accepted_at:'2026-05-11T10:00:00',finished_at:'2026-05-11T10:01:00',
        metadata_basis:'captured_at_run_admission',execution_basis:'captured_at_run_admission',
        input:{start_date:'2026-05-11',end_date:'2026-05-12',ready_check:false,missing_resource_policy:'exclude',completed_policy:'preserve_actuals',
          material_strategy:'strict',time_budget_seconds:10},
        algorithm:{...candidateAlgorithm,...compareBusinessFields},
        baseline:{baseline_ref:h.reference(533),version:1,kind:'admission_official',captured_at:'2026-05-11T10:00:00',captured_task_count:1}},
      reference:null,batch_ref:null,tasks:compareTasks,task_count:2,candidate_task_count:2,tasks_complete:true,
      unplanned_operations:[],unplanned_operation_count:0,
      gantt_graph:compareGraph,task_span:{start:sameSeg1.start,end:addedTask.end},time_scope:candidateScope,
      blocked_reasons:candidateBlocked,
      delivery_risks:{items:[],summary:{closed_out_batch_count:0,completed_actual_batch_count:0}}};
    h.serve({['GET /api/workbench/v1/scheduling/candidates/'+compareData.candidate.candidate_ref+'/baseline']:()=>h.route.envelope({comparisons:[baselineComparison,addedComparison],
      generation:{accepted_at:'2026-05-11T10:00:00'},baseline:{captured_task_count:1,reason:null},execution_affected_count:1,data_gaps:[]})});
    const ControlledCandidateGantt = props => {
      const RunBaselineControls = h.module('RunBaselineControls.jsx');
      const canCompare = Boolean(props.comparison && props.comparison.baseline.comparison_available);
      const changedOps = h.runtime.React.useMemo(() => new Set(props.comparison ? props.comparison.operations.changed_operation_refs : []), [props.comparison]);
      const rawBaseline = RunBaselineControls.useBaseline(props.data, canCompare);
      const [changedOnly, setChangedOnly] = h.runtime.React.useState(false);
      const [baselineSelected, setBaselineSelected] = h.runtime.React.useState(null);
      const baseline = { ...rawBaseline, toggle: next => { rawBaseline.toggle(next); if (!next) setBaselineSelected(null); } };
      const chosenBaseline = !props.selected && baseline.enabled && baseline.result && baselineSelected && baselineSelected.baselineResult === baseline.result ? baselineSelected.item : null;
      return h.runtime.React.createElement(RunCandidateGantt, {
        ...props,
        canCompare,
        changedOps,
        baseline,
        changedOnly: canCompare && changedOnly,
        onChangedOnlyChange: setChangedOnly,
        baselineSelected: chosenBaseline,
        locateRequest: null,
        onConsumeLocate: () => {},
        expanded: false,
        onToggleExpanded: () => {},
        onSelect: (task, seg, open) => { if (task) setBaselineSelected(null); props.onSelect(task, seg, open); },
        onBaselineSelect: item => setBaselineSelected(item ? { item, baselineResult: baseline.result } : null),
      });
    };
    const comparison={baseline:{available:true,comparison_available:true,reason:null},operations:{operation_count:2,changed_operation_refs:[addedComparison.operation_ref]}};
    const mountedBase=h.mount(ControlledCandidateGantt,{data:compareData,prepared:h.prepare(RunCandidateModel,compareData),query:'',selected:null,selectedSegment:null,comparison,onQuery:()=>{},onSelect:()=>{},subject:'候选'}); await mountedBase.settle();
    h.walk(mountedBase.tree).find(node=>node.type==='input'&&node.props.type==='checkbox'&&!node.props['aria-label']).props.onChange({target:{checked:true}});
    await mountedBase.settle();
    const baseLane=()=>h.walk(mountedBase.tree).find(node=>node.type==='canvas'&&node.props['data-baseline-lane']);
    const baseText=()=>baseLane().props['aria-label'], baseKey=async key=>{baseLane().props.onKeyDown({key,preventDefault:()=>{}}); await mountedBase.settle();};
    const baseLocate=()=>h.walk(mountedBase.tree).find(node=>node.type==='button'&&node.props['aria-label']==='定位选中候选任务');
    const listButton=operationRef=>{
      const row=h.walk(mountedBase.tree).find(node=>node.props['data-baseline-operation']===operationRef);
      return row&&h.walk(row).find(node=>node.type==='button');
    };
    assert.equal(baseLane().props['data-item-count'],2); assert(!baseText().includes('\n'),'An unselected original lane only names itself');
    assert(baseText().includes('，1 道安排'),'Two original segments of one operation count as one arrangement: '+baseText());
    await baseKey('ArrowRight');
    assert(baseText().includes('原安排 · B1')&&baseText().includes('第 1 / 2 段实占')&&baseText().includes('First Operator'),baseText());
    assert.equal(baseLocate().props.disabled,true,'ArrowRight moves the baseline cursor without selecting yet');
    await baseKey('ArrowRight');
    assert(baseText().includes('第 2 / 2 段实占')&&baseText().includes('Second Operator'),baseText());
    await baseKey('Enter');
    assert.equal(baseLocate().props.disabled,false,'Enter selects the focused baseline segment');
    h.walk(mountedBase.tree).find(node=>node.type==='button'&&h.text(node)==='批次').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    assert.equal(baseLane().props['data-item-count'],1,'The batch view draws the original arrangement as one whole bar');
    assert(baseText().includes('第 2 / 2 段实占')&&baseText().includes('Second Operator'),baseText());
    await baseKey('Enter');
    assert(baseText().includes('原安排 · B1')&&!baseText().includes('段实占'),'Choosing the whole original bar describes the whole operation: '+baseText());
    h.walk(mountedBase.tree).find(node=>node.type==='button'&&h.text(node)==='设备').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    h.walk(mountedBase.tree).find(node=>node.type==='button'&&node.props['aria-label']==='关闭原安排工序对照').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    assert(!baseText().includes('\n')&&baseLocate().props.disabled,'Closing comparison detail clears the original selection and disables locate');
    listButton(baselineComparison.operation_ref).props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    assert(baseText().includes('原安排 · B1'),'Choosing a comparison row highlights the original operation on the canvas: '+baseText());
    assert.equal(baseLocate().props.disabled,false,'Choosing a comparison row with an original arrangement enables locate');
    const segRows=h.walk(mountedBase.tree).filter(node=>node.props['data-baseline-segment']);
    assert.deepEqual(segRows.map(node=>node.props['aria-current']),['true','true'],'Choosing a comparison row marks every original segment current');
    h.walk(mountedBase.tree).find(node=>node.type==='button'&&h.text(node)==='批次').props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    assert(baseText().includes('原安排 · B1')&&!baseText().includes('段实占'),'Comparison row selection projects as the whole operation in batch view: '+baseText());
    listButton(addedComparison.operation_ref).props.onClick({currentTarget:{},preventDefault:()=>{}}); await mountedBase.settle();
    const addedDetail=h.walk(mountedBase.tree).find(node=>node.props['aria-label']==='原安排工序对照');
    assert(addedDetail&&h.text(addedDetail).includes('原安排没有该工序安排。'),'Choosing a newly scheduled row still opens its comparison detail');
    assert.equal(baseLocate().props.disabled,true,'Choosing a row without an original arrangement keeps locate disabled');
    assert(!baseText().includes('\n'),'A row without an original arrangement highlights no baseline lane');
    mountedBase.unmount();
  }
  // 聚焦某台设备时：原安排画布按资源焦点筛，不冒出无关设备的泳道，对照列表只列至少一侧占用这台设备的工序；
  // 选中原安排条后父层传入候选 selected（模拟下方任务表点「详情」）：当帧立即切回候选任务、清空原安排选中，之后清空 selected 不复活旧选中。
  {
    const inspectBatchRef=h.reference(538);
    const wholeBatch={batch_ref:inspectBatchRef,piece_id:null,quantity:3,batch_quantity:3,quantity_reason:null,quantity_basis:'batch',occupied_segments:[],execution_at_generation:unreportedAtGeneration};
    const firstTask={...candidateTask,...wholeBatch,row_ref:h.reference(543),operation_ref:h.reference(544),sequence:10,process_label:'精车',start:'2026-05-11T08:00:00',end:'2026-05-11T09:00:00',machine:m1,operator:o1,
      occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref]};
    const focusTask={...candidateTask,...wholeBatch,row_ref:h.reference(541),operation_ref:h.reference(542),sequence:20,process_label:'粗车',start:'2026-05-11T09:00:00',end:'2026-05-11T10:00:00',machine:m2,operator:o2,
      occupied_machine_refs:[m2.ref],occupied_operator_refs:[o2.ref]};
    const otherTask={...candidateTask,...wholeBatch,row_ref:h.reference(547),operation_ref:h.reference(548),sequence:40,process_label:'热处理',start:'2026-05-11T10:00:00',end:'2026-05-11T11:00:00',machine:m1,operator:o1,
      occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref]};
    const inspectTasks=[firstTask,focusTask,otherTask];
    const inspectGraph={state:'available',reason:null,scope:'full_candidate',
      nodes:inspectTasks.map((task,index)=>({task_ref:task.row_ref,operation_ref:task.operation_ref,batch_id:'B1',piece_id:null,sequence:task.sequence,process_label:task.process_label,
        start:task.start,end:task.end,predecessor_operation_refs:index?[inspectTasks[index-1].operation_ref]:[]})),
      critical_task_refs:inspectTasks.map(task=>task.row_ref),
      critical_edges:inspectTasks.slice(1).map((task,index)=>({from_task_ref:inspectTasks[index].row_ref,to_task_ref:task.row_ref,edge_type:'process'}))};
    // 原安排一侧是采用时已准入的归档行，没有缺口列表；候选一侧见 candidateSide。
    const row=(task,rowRef)=>({operation_ref:task.operation_ref,batch_ref:task.batch_ref,batch_label:'B1',part_label:task.part_label,piece_id:task.piece_id,sequence:task.sequence,process_label:task.process_label,
      status:'matched',candidate:candidateSide(task),baseline_segment:baselineSegment(task,rowRef),comparison_available:true,
      delta:{start_hours:0,end_hours:0,elapsed_hours:0,machine_changed:false,operator_changed:false,supplier_changed:false,effective_processing_hours:null},
      execution_at_generation:unreportedAtGeneration,execution_affected:false,reasons:[],data_gaps:[]});
    const inspectBusinessFields={...businessFields,evaluations:{min_overdue:{field_order:minOverdueFields,score:[0,0,0,0,3,0],
      scoring_scope:{scheduled_operation_count:3,complete_batch_count:1,objective_scope:'all_batches',components_known:true,is_complete:true}}}};
    const inspectAlgorithm={...candidateAlgorithm,...inspectBusinessFields};
    const inspectGeneration={run_ref:h.reference(302),accepted_at:'2026-05-11T07:00:00',finished_at:'2026-05-11T07:01:00',
      metadata_basis:'captured_at_run_admission',execution_basis:'captured_at_run_admission',
      input:{start_date:'2026-05-11',end_date:'2026-05-12',ready_check:false,missing_resource_policy:'exclude',completed_policy:'preserve_actuals',
        material_strategy:'strict',time_budget_seconds:10},
      algorithm:inspectAlgorithm,
      baseline:{baseline_ref:h.reference(539),version:1,kind:'admission_official',captured_at:'2026-05-11T07:00:00',captured_task_count:3}};
    const inspectData={
      candidate:{candidate_ref:h.reference(540),run_ref:h.reference(302),label:'候选B',status:'completed',task_count:3,completeness:'complete',
        metrics:{},...inspectBusinessFields},
      generation:inspectGeneration,reference:null,batch_ref:null,
      tasks:inspectTasks,task_count:3,candidate_task_count:3,tasks_complete:true,
      unplanned_operations:[],unplanned_operation_count:0,
      gantt_graph:inspectGraph,task_span:{start:firstTask.start,end:otherTask.end},time_scope:candidateScope,
      blocked_reasons:candidateBlocked,
      delivery_risks:{items:[],summary:{closed_out_batch_count:0,completed_actual_batch_count:0}}};
    const inspectComparisons=[row(firstTask,h.reference(546)),row(focusTask,h.reference(545)),row(otherTask,h.reference(549))];
    const inspectFocus={kind:'machine',ref:m2.ref};
    h.serve({['GET /api/workbench/v1/scheduling/candidates/'+inspectData.candidate.candidate_ref+'/baseline']:()=>h.route.envelope({comparisons:inspectComparisons,
      generation:{accepted_at:'2026-05-11T07:00:00'},baseline:{captured_task_count:3,reason:null},execution_affected_count:0,data_gaps:[]})});
    const comparison={baseline:{comparison_available:true},operations:{changed_operation_refs:[]}};
    const inspectProps={data:inspectData,prepared:h.prepare(RunCandidateModel,inspectData),query:'',selected:null,selectedSegment:null,comparison,
      onQuery:()=>{},onSelect:()=>{},resourceFocus:inspectFocus,subject:'候选'};
    const ControlledInspectGantt = props => {
      const RunBaselineControls = h.module('RunBaselineControls.jsx');
      const canCompare = Boolean(props.comparison && props.comparison.baseline.comparison_available);
      const changedOps = h.runtime.React.useMemo(() => new Set(props.comparison ? props.comparison.operations.changed_operation_refs : []), [props.comparison]);
      const rawBaseline = RunBaselineControls.useBaseline(props.data, canCompare);
      const [changedOnly, setChangedOnly] = h.runtime.React.useState(false);
      const [baselineSelected, setBaselineSelected] = h.runtime.React.useState(null);
      const baseline = { ...rawBaseline, toggle: next => { rawBaseline.toggle(next); if (!next) setBaselineSelected(null); } };
      h.runtime.React.useEffect(() => { if (props.selected) setBaselineSelected(null); }, [props.selected]);
      const chosenBaseline = !props.selected && baseline.enabled && baseline.result && baselineSelected && baselineSelected.baselineResult === baseline.result ? baselineSelected.item : null;
      return h.runtime.React.createElement(RunCandidateGantt, {
        ...props,
        canCompare,
        changedOps,
        baseline,
        changedOnly: canCompare && changedOnly,
        onChangedOnlyChange: setChangedOnly,
        baselineSelected: chosenBaseline,
        locateRequest: null,
        onConsumeLocate: () => {},
        expanded: false,
        onToggleExpanded: () => {},
        onSelect: (task, seg, open) => { if (task) setBaselineSelected(null); props.onSelect(task, seg, open); },
        onBaselineSelect: item => setBaselineSelected(item ? { item, baselineResult: baseline.result } : null),
      });
    };
    const mountedInspect=h.mount(ControlledInspectGantt,inspectProps);
    try {
      await mountedInspect.settle();
      h.walk(mountedInspect.tree).find(node=>node.type==='input'&&node.props.type==='checkbox'&&!node.props['aria-label']).props.onChange({target:{checked:true}});
      await mountedInspect.settle();
      const sourceBanner=h.walk(mountedInspect.tree).find(node=>node.props['data-candidate-comparison-source']);
      assert(sourceBanner&&h.text(sourceBanner).includes('候选B')&&h.text(sourceBanner).includes('排产时的正式计划 v1'),'A real candidate workspace renders its comparison source banner');
      const summary=()=>h.walk(mountedInspect.tree).find(node=>node.type==='summary'&&h.text(node).startsWith('原安排对照明细'));
      assert.equal(h.text(summary()).replace(/\s+/g,''),'原安排对照明细（1）','A resource focus lists only the operations on the focused machine');
      const detail=()=>h.walk(mountedInspect.tree).find(node=>node.props['aria-label']==='原安排工序对照');
      const baseLanes=()=>h.walk(mountedInspect.tree).filter(node=>node.type==='canvas'&&node.props['data-baseline-lane']),
        candLanes=()=>h.walk(mountedInspect.tree).filter(node=>node.type==='canvas'&&node.props['data-candidate-lane']),
        laneText=node=>node.props['aria-label'];
      assert(baseLanes().length===1&&laneText(baseLanes()[0]).includes('Second Machine'),'The original canvas keeps the focused machine lane only: '+baseLanes().map(laneText).join(' | '));
      assert(!baseLanes().some(node=>laneText(node).includes('First Machine')),'An unrelated machine never gets an original lane');
      baseLanes()[0].props.onKeyDown({key:'Enter',preventDefault:()=>{}}); await mountedInspect.settle();
      assert(detail()&&h.text(detail()).includes('粗车'),'Selecting an original bar opens that operation\'s comparison detail');
      assert(laneText(baseLanes()[0]).includes('\n')&&laneText(baseLanes()[0]).includes('粗车'),laneText(baseLanes()[0]));
      const inspectLocate=()=>h.walk(mountedInspect.tree).find(node=>node.type==='button'&&node.props['aria-label']==='定位选中候选任务');
      mountedInspect.render({...inspectProps,selected:focusTask,selectedSegment:null});
      assert(laneText(candLanes()[0]).includes('\n')&&laneText(candLanes()[0]).includes('粗车'),'Parent candidate selection highlights the candidate lane immediately');
      assert(!laneText(baseLanes()[0]).includes('\n'),'Parent candidate selection clears the original lane selection immediately');
      assert(!detail(),'Parent candidate selection closes the original comparison detail immediately');
      assert.equal(inspectLocate().props.disabled,false,'Locate targets the newly selected candidate task');
      await mountedInspect.settle();
      mountedInspect.render({...inspectProps,selected:null,selectedSegment:null}); await mountedInspect.settle();
      assert(!laneText(baseLanes()[0]).includes('\n')&&!detail(),'Clearing candidate selection does not revive stale original selection');
      assert.equal(h.text(summary()).replace(/\s+/g,''),'原安排对照明细（1）');
    } finally {
      mountedInspect.unmount();
    }
    // 对照列表滚动后，在候选泳道上悬停只更新提示，不触发 ComparisonList 将 scrollTop 拉回选中首行。
    {
      const scrollPad=n=>String(n).padStart(2,'0');
      const scrollTime=index=>{const total=8*60+index*15; return '2026-05-11T'+scrollPad(Math.floor(total/60))+':'+scrollPad(total%60)+':00';};
      const scrollTasks=Array.from({length:25},(_,index)=>({...candidateTask,...wholeBatch,row_ref:h.reference(700+index*3),operation_ref:h.reference(701+index*3),
        sequence:(index+1)*10,process_label:'工序'+String(index+1),start:scrollTime(index),end:scrollTime(index+1),
        machine:m1,operator:o1,occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref]}));
      const scrollComparisons=scrollTasks.map((task,index)=>row(task,h.reference(702+index*3)));
      assert.equal(scrollComparisons[0].candidate.elapsed_hours,0.25);
      const scrollGraph={state:'available',reason:null,scope:'full_candidate',
        nodes:scrollTasks.map((task,index)=>({task_ref:task.row_ref,operation_ref:task.operation_ref,batch_id:'B1',piece_id:null,sequence:task.sequence,process_label:task.process_label,
          start:task.start,end:task.end,predecessor_operation_refs:index?[scrollTasks[index-1].operation_ref]:[]})),
        critical_task_refs:scrollTasks.map(task=>task.row_ref),
        critical_edges:scrollTasks.slice(1).map((task,index)=>({from_task_ref:scrollTasks[index].row_ref,to_task_ref:task.row_ref,edge_type:'process'}))};
      const scrollBusinessFields={...businessFields,evaluations:{min_overdue:{field_order:minOverdueFields,score:[0,0,0,0,6.25,0],
        scoring_scope:{scheduled_operation_count:25,complete_batch_count:1,objective_scope:'all_batches',components_known:true,is_complete:true}}}};
      const scrollData={...inspectData,
        candidate:{...inspectData.candidate,candidate_ref:h.reference(699),task_count:25,...scrollBusinessFields},
        generation:{...inspectData.generation,algorithm:{...candidateAlgorithm,...scrollBusinessFields},
          baseline:{...inspectData.generation.baseline,captured_task_count:25}},
        tasks:scrollTasks,task_count:25,candidate_task_count:25,gantt_graph:scrollGraph,task_span:{start:scrollTasks[0].start,end:scrollTasks[24].end}};
      h.serve({['GET /api/workbench/v1/scheduling/candidates/'+scrollData.candidate.candidate_ref+'/baseline']:()=>h.route.envelope({comparisons:scrollComparisons,
        generation:{accepted_at:'2026-05-11T07:00:00'},baseline:{captured_task_count:25,reason:null},execution_affected_count:0,data_gaps:[]})});
      const scrollComparison={baseline:{comparison_available:true},operations:{changed_operation_refs:[]}};
      const mountedScroll=h.mount(ControlledInspectGantt,{data:scrollData,prepared:h.prepare(RunCandidateModel,scrollData),query:'',selected:null,selectedSegment:null,
        comparison:scrollComparison,onQuery:()=>{},onSelect:()=>{},subject:'候选'});
      try {
        await mountedScroll.settle();
        h.walk(mountedScroll.tree).find(node=>node.type==='input'&&node.props.type==='checkbox'&&!node.props['aria-label']).props.onChange({target:{checked:true}});
        await mountedScroll.settle();
        h.walk(mountedScroll.tree).find(node=>node.type==='details'&&node.props.className==='rb-panel').props.onToggle({currentTarget:{open:true}});
        await mountedScroll.settle();
        const firstRow=h.walk(mountedScroll.tree).find(node=>node.props['data-baseline-operation']===scrollComparisons[0].operation_ref);
        h.walk(firstRow).find(node=>node.type==='button').props.onClick({currentTarget:{},preventDefault:()=>{}});
        await mountedScroll.settle();
        const listNode=h.walk(mountedScroll.tree).find(node=>node.props['data-baseline-list']);
        listNode.dom.scrollTop=400; listNode.props.onScroll({currentTarget:listNode.dom});
        await mountedScroll.settle();
        assert.equal(listNode.dom.scrollTop,400);
        const candLane=h.walk(mountedScroll.tree).find(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
        candLane.props.onMouseMove({clientX:10,clientY:20});
        await mountedScroll.settle();
        assert(h.walk(mountedScroll.tree).some(node=>node.props.role==='tooltip'),'Hovering the candidate lane shows the tooltip');
        assert.equal(listNode.dom.scrollTop,400,'Hovering the candidate lane keeps ComparisonList scrollTop intact');
      } finally {
        mountedScroll.unmount();
      }
    }
  }
  // 在所选条内移动鼠标只更新悬停提示：选中解析 pick 引用不变，泳道画布不重绘（不重复读计算样式），也不重扫 SegmentLaneModel.taskCount。
  {
    const mountedHover=h.mount(RunCandidateGantt,sameProps); await mountedHover.settle();
    const lane=()=>h.walk(mountedHover.tree).find(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
    const frames=()=>new Promise(resolve=>setTimeout(resolve,5)), computed=h.runtime.getComputedStyle, origTaskCount=SegmentLaneModel.taskCount; await frames();
    let paints=0, taskCountScans=0;
    h.runtime.getComputedStyle=node=>{paints++;return computed(node);};
    SegmentLaneModel.taskCount=(...args)=>{taskCountScans++;return origTaskCount(...args);};
    try {
      for (const clientX of [10,11]) { lane().props.onMouseMove({clientX,clientY:20}); await mountedHover.settle(); await frames(); }
    } finally {
      h.runtime.getComputedStyle=computed; SegmentLaneModel.taskCount=origTaskCount;
    }
    assert(h.walk(mountedHover.tree).some(node=>node.props.role==='tooltip'),'The hover reached the selected bar');
    assert.equal(paints,0,'Hovering inside the selected bar repaints no lane canvas');
    assert.equal(taskCountScans,0,'Hovering reuses precomputed row.taskCount without rescanning SegmentLaneModel.taskCount');
    mountedHover.unmount();
  }
  // R11 MAJOR 2：依赖线对多段实占任务合并首尾段锚点（前序入边连首段起点，后序出边从末段终点引出）。
  const predTask={...candidateTask,row_ref:h.reference(519),operation_ref:h.reference(520),sequence:10,start:'2026-05-11T07:00:00',end:'2026-05-11T08:00:00',
    machine:m1,operator:o1,occupied_machine_refs:[m1.ref],occupied_operator_refs:[o1.ref],occupied_segments:[]};
  const midTask={...multiSegTask,row_ref:h.reference(521),operation_ref:h.reference(522),sequence:20};
  const succTask={...candidateTask,row_ref:h.reference(523),operation_ref:h.reference(524),sequence:30,start:'2026-05-11T10:00:00',end:'2026-05-11T11:00:00',
    machine:m2,operator:o2,occupied_machine_refs:[m2.ref],occupied_operator_refs:[o2.ref],occupied_segments:[]};
  const chainGraph={state:'available',reason:null,scope:'full_candidate',critical_task_refs:[],critical_edges:[],nodes:[
    {task_ref:predTask.row_ref,operation_ref:predTask.operation_ref,batch_id:'B1',piece_id:null,sequence:10,process_label:'粗车',predecessor_operation_refs:[]},
    {task_ref:midTask.row_ref,operation_ref:midTask.operation_ref,batch_id:'B1',piece_id:null,sequence:20,process_label:'半精车',predecessor_operation_refs:[predTask.operation_ref]},
    {task_ref:succTask.row_ref,operation_ref:succTask.operation_ref,batch_id:'B1',piece_id:null,sequence:30,process_label:'精车',predecessor_operation_refs:[midTask.operation_ref]},
  ]};
  const chainData={...formalData,tasks:[predTask,midTask,succTask],task_count:3,task_span:{start:predTask.start,end:succTask.end},gantt_graph:chainGraph};
  const chainLayout=candidateLayout(chainData);
  const m1Row=chainLayout.rows.find(row=>row.id===m1.ref), m2Row=chainLayout.rows.find(row=>row.id===m2.ref);
  const graphLocs=GanttGraph.locations(chainLayout,{candidate:true});
  const midLoc=graphLocs.get(midTask.row_ref);
  assert.equal(midLoc.boxes.length,2,'Both drawn segments belong to the operation');
  assert.equal(midLoc.in.start,PointGanttModel.instant(seg1.start)); assert.equal(midLoc.in.y,m1Row.top+27);
  assert.equal(midLoc.out.end,PointGanttModel.instant(seg2.end)); assert.equal(midLoc.out.y,m2Row.top+27);
  const chainActive=GanttGraph.selection(GanttGraph.create(chainGraph),{enabled:true,targetRef:midTask.row_ref});
  const chainPaths=GanttGraph.paths(chainActive,chainLayout,800,{left:0,top:0,width:800,height:chainLayout.height},{locationIndex:GanttGraph.locationIndex(graphLocs)}).paths;
  const inEdge=chainPaths.find(e=>e.from_task_ref===predTask.row_ref&&e.to_task_ref===midTask.row_ref);
  const outEdge=chainPaths.find(e=>e.from_task_ref===midTask.row_ref&&e.to_task_ref===succTask.row_ref);
  assert(inEdge&&inEdge.d.startsWith('M200,'+(m1Row.top+27)+' H200'),inEdge&&inEdge.d);
  assert(outEdge&&outEdge.d.startsWith('M600,'+(m2Row.top+27)+' H600'),outEdge&&outEdge.d);
}
assert.strictEqual(JSON.stringify(focusedData),sourceBefore,'A resource drill keeps the complete saved arrangements immutable');
const external={...candidateTask,source:'external',machine:null,operator:null,supplier:{ref:h.reference(403),label:'外协商A'},occupied_machine_refs:[],occupied_operator_refs:[],data_gaps:[]};
assert.equal(RunCandidateModel.resourceLabel(external,'machine'),'不适用');
assert.equal(RunCandidateModel.resourceLabel(external,'supplier'),'外协商A');
assert.equal(RunCandidateModel.resourceLabel({...external,row_ref:null,status:'unscheduled'},'operator'),'尚未安排');
// MINOR 5：候选与原安排共享同一套可搜索字段规则，分件标识与外协供应商名称在两侧均可命中。
{
  const pieceTask={...candidateTask,row_ref:h.reference(560),operation_ref:h.reference(561),piece_id:'piece-a',data_gaps:[]};
  const supplierTask={...external,row_ref:h.reference(562),operation_ref:h.reference(563),piece_id:null,data_gaps:[]};
  const searchData={tasks:[pieceTask,supplierTask],unplanned_operations:[],gantt_graph:routeData.gantt_graph,
    task_span:{start:pieceTask.start,end:pieceTask.end},time_scope:candidateScope};
  const searchPrepared=RunCandidateModel.prepare(searchData);
  const searchCandidate=RunCandidateModel.selectPrepared(RunCandidateModel.groupPrepared(searchPrepared,'machine',null),'',null);
  const searchComparisons=[
    matchedRow(pieceTask,pieceTask,baselineSegment(pieceTask,h.reference(564))),
    matchedRow(supplierTask,supplierTask,baselineSegment(supplierTask,h.reference(565)))
  ];
  const searchBaseline=RunBaselineModel.groupPrepared(RunBaselineModel.prepare({comparisons:searchComparisons}),'machine',null,searchPrepared.range);
  assert.deepEqual(RunCandidateModel.matching(searchPrepared,'分件 piece-a',null),[pieceTask]);
  assert.deepEqual(RunBaselineModel.selectPrepared(searchCandidate,searchBaseline,'分件 piece-a',null,true).comparisons.map(entry=>entry.operation_ref),[pieceTask.operation_ref]);
  assert.deepEqual(RunCandidateModel.matching(searchPrepared,'外协商A',null),[supplierTask]);
  assert.deepEqual(RunBaselineModel.selectPrepared(searchCandidate,searchBaseline,'外协商A',null,true).comparisons.map(entry=>entry.operation_ref),[supplierTask.operation_ref]);
}
data.resources.push({ref:h.reference(202),label:'Original machine'});
data.projections.baseline={state:'available',items_complete:true,items:[{operation_ref:task.operation_ref,change:'changed',
  changed_fields:['start','end','machine_ref'],
  before_resources:{machine:[{ref:h.reference(202),label:'Original machine'}],operator:[{ref:task.operator_ref,label:'Operator 1'}]},
  after_resources:{machine:[{ref:task.machine_ref,label:'Machine 1'}],operator:[{ref:task.operator_ref,label:'Operator 1'}]},
  before_in_scope:true,after_in_scope:true,
  before:{...task,start:'2026-05-11T07:00:00',end:'2026-05-11T10:00:00',machine_ref:h.reference(202)},after:task}]};
const comparison=h.render(PlanDetailsUI.TaskDetail,{data,prepared:h.prepare(PlanGanttModel,data),graph:GanttGraph.create(data.gantt_graph),selected:{task,before:false},onSelect:()=>{},renderTrial:()=>null,onCollapse:()=>{}});
const comparisonNodes=h.walk(comparison);
for (const value of ['延后 60 分钟','提前 60 分钟','Original machine → Machine 1'])
  assert(comparisonNodes.some(node=>node.type==='dd'&&h.text(node)===value),value);
assert(!comparisonNodes.some(node=>node.type==='dt'&&h.text(node)==='人员变化'),'Unchanged resources add no redundant change row');
// 采用链路里移出本版的工序只有整批结案退出一种来源：移除项显示“结案退出”。
{
  const removedData=h.fixture(), removedTask=removedData.tasks[0];
  const original={...removedTask,task_ref:h.reference(303),start:'2026-05-11T07:00:00',end:'2026-05-11T10:00:00'};
  removedData.projections.baseline={state:'available',items_complete:true,items:[{operation_ref:removedTask.operation_ref,change:'removed',
    changed_fields:[],before_resources:{machine:[{ref:original.machine_ref,label:'Machine 1'}],operator:[{ref:original.operator_ref,label:'Operator 1'}]},
    after_resources:{machine:[],operator:[]},before:original,after:null,before_in_scope:true,after_in_scope:false}]};
  const removed=h.render(PlanDetailsUI.TaskDetail,{data:removedData,prepared:h.prepare(PlanGanttModel,removedData),graph:GanttGraph.create(removedData.gantt_graph),
    selected:{task:original,before:true},onSelect:()=>{},renderTrial:()=>null,onCollapse:()=>{}});
  const removedNodes=h.walk(removed), change=removedNodes.findIndex(node=>node.type==='dt'&&h.text(node)==='变化');
  assert(change>=0&&h.text(removedNodes.slice(change).find(node=>node.type==='dd'))==='结案退出','A removed operation reads 结案退出');
}
// A real resource-table click opens the same formal plan/scope and leaves the source table restorable.
const resourceData=h.fixture(), navigated=[], remembered=[], initial={plan_ref:resourceData.plan.plan_ref,
  range_start:'2026-05-11T07:59:59.123400',range_end:'2026-05-11T12:00:00.654321',
  query:'source-only search',projection_tab:'load',projection_page:1};
Object.assign(resourceData.plan,{display_name:'Formal plan 5',is_current_official:true});
Object.assign(resourceData.scope,{range_start:initial.range_start,range_end:initial.range_end});
Object.assign(resourceData.time_scope,{range_start:initial.range_start,range_end:initial.range_end});
const selectedResource={kind:'operator',resource_ref:resourceData.tasks[0].operator_ref,label:'Operator 1',
  state:'available',operation_count:resourceData.tasks.length,capacity_basis:'personal_or_operator_shift_calendar',
  available_hours:4,available_occupied_hours:2,utilization:.5,arranged_hours:2,occupied_hours:2,
  overlap_hours:0,excess_arranged_hours:0,outside_available_hours:0,capacity_shortfall_hours:0,capacity_insufficient:false,
  metric_version:'decision-resource-v4',available_overlap_hours:0,has_overlap:false,conflict_segments:[],
  outside_calendar_basis:'reservation_span_outside_work_calendar',conflict_basis:'work_calendar_reservation_overlap',issues:[],
  task_refs:resourceData.tasks.map(task=>task.task_ref),
  segments:resourceData.tasks.map(task=>({start:task.start,end:task.end,concurrent_operations:1}))};
const conflictData=h.fixture(), conflictResource={...selectedResource,overlap_hours:1,
  task_refs:conflictData.tasks.map(task=>task.task_ref),
  segments:[{start:conflictData.tasks[0].start,end:conflictData.tasks[0].end,concurrent_operations:2}]};
conflictData.projections.occupancy={state:'available',plan_ref:conflictData.plan.plan_ref,basis:'selected_plan_only',
  time_scope:conflictData.time_scope,resources:[conflictResource],issues:[]};
assert.equal(PlanDetailsUI.conflictRows(conflictData).rows.length,0,'Natural reservation overlap outside the work calendar is not a calendar conflict');
Object.assign(conflictResource,{has_overlap:true,available_overlap_hours:.25,conflict_segments:[{
  start:'2026-05-11T08:15:00',end:'2026-05-11T08:30:00',concurrent_operations:2,
  task_refs:conflictData.tasks.map(task=>task.task_ref)}]});
const calendarConflicts=PlanDetailsUI.conflictRows(conflictData).rows;
assert.equal(calendarConflicts.length,1); assert.equal(calendarConflicts[0].start,'2026-05-11T08:15:00');
assert.equal(calendarConflicts[0].end,'2026-05-11T08:30:00','The UI consumes the authoritative calendar segment without rebuilding natural-span conflicts');
resourceData.projections.occupancy.resources=Array.from({length:20},(_,index)=>({...selectedResource,
  resource_ref:h.reference(600+index),label:'Other resource '+index})).concat(selectedResource);
const resourceBefore=JSON.stringify(resourceData),
  oldSessionQuery=SessionQuery.useQuery, oldSnapshot=WorkbenchPageContext.useSnapshot;
const resourceResult={data:resourceData,meta:{as_of:'2026-05-11T12:00:00',snapshot_ref:'resource-read'},warnings:[]};
try {
  SessionQuery.useQuery=(_read,dependencies)=>{
    const result=dependencies[0]===resourceData.plan.plan_ref?resourceResult:{data:{plans:[resourceData.plan],page:{has_more:false}},warnings:[]};
    return {loading:false,error:null,reload:()=>{},result,shown:result};
  };
  WorkbenchPageContext.useSnapshot=value=>remembered.push(JSON.parse(JSON.stringify(value)));
  const props={view:'analysis',
    initialContext:initial,onNavigate:(target,context)=>navigated.push({target,context}),renderTrial:()=>null};
  const resourcePage=h.render(PlanWorkspace,props), resourceButton=h.walk(resourcePage)
    .find(node=>node.type==='button'&&h.text(node)==='Operator 1');
  assert(resourceButton,'The second resource page is restored before the resource is clicked');
  resourceButton.props.onClick({currentTarget:{}});
  assert.equal(navigated.length,1); assert.equal(navigated[0].target,'gantt');
  const target=navigated[0].context;
  for (const key of ['plan_ref','range_start','range_end','projection_tab','projection_page']) assert.equal(target[key],initial[key],key);
  assert.equal(target.resource_kind,'operator'); assert.equal(target.gantt_mode,'operator','The operator load row groups the gantt by operator');
  assert.equal(target.selected_task_ref,resourceData.tasks[0].task_ref);
  assert.equal(target.selected_task_side,'current');
  assert.equal(target.query,'','The resource opens by saved task identity rather than the source search text');
  const targetGantt=h.render(PlanGantt,{data:resourceData,prepared:h.prepare(PlanGanttModel,resourceData),graph:GanttGraph.create(resourceData.gantt_graph),asOf:resourceResult.meta.as_of,baselineSlice:h.slice(),graphSlice:h.slice(),
    query:target.query,mode:target.gantt_mode,onModeChange:()=>{},selected:{task:resourceData.tasks[0],before:false,locate:true},onSelect:()=>{},onQuery:()=>{}});
  assert(h.walk(targetGantt).some(node=>node.props['aria-label']==='人员甘特时间轴'));
  assert(h.walk(targetGantt).some(node=>node.props['data-plan-task']===target.selected_task_ref&&node.props['aria-pressed']===true));
  const sourceContext=remembered[0];
  for (const key of Object.keys(initial)) assert.equal(sourceContext[key],initial[key],key);
  const returned=h.render(PlanWorkspace,{...props,initialContext:sourceContext});
  assert(h.walk(returned).some(node=>node.type==='table'&&node.props['aria-label']==='资源负荷列表'));
  assert(h.walk(returned).some(node=>node.type==='button'&&h.text(node)==='Operator 1'),'Return keeps the source resource page');
  assert.equal(JSON.stringify(resourceData),resourceBefore);
} finally {
  SessionQuery.useQuery=oldSessionQuery; WorkbenchPageContext.useSnapshot=oldSnapshot;
}
// A saved original task retains its own permanent identity and side on return.
const returnData=h.fixture(), returnTask=returnData.tasks[0], originalTask={...returnTask,plan_ref:h.reference(99),task_ref:h.reference(300),
  start:'2026-05-11T07:00:00',end:'2026-05-11T08:00:00'};
// Place four resource lanes ahead of Machine 1 so locating originalTask produces real vertical scrollTop > 0
// even at 1x zoom (where horizontal maxLeft === 0 under GanttViewport clamping).
const fillerTasks=[];
for (let i=1;i<=4;i++) {
  const mRef=h.reference(300+i);
  returnData.resources.push({ref:mRef,business_code:'0-M'+i,label:'0-Machine '+i});
  fillerTasks.push({...returnTask,task_ref:h.reference(310+i),operation_ref:h.reference(320+i),machine_ref:mRef,machine_label:'0-Machine '+i});
}
returnData.tasks=[...fillerTasks,...returnData.tasks];
Object.assign(returnData.plan,{display_name:'Formal plan 5',is_current_official:true});
returnData.projections.baseline={state:'available',items_complete:true,baseline_plan:{...returnData.plan,plan_ref:originalTask.plan_ref,version:4},
  items:[{operation_ref:originalTask.operation_ref,change:'changed',changed_fields:['start','end'],
    before_resources:{machine:[{ref:originalTask.machine_ref,label:'Machine 1'}],operator:[{ref:originalTask.operator_ref,label:'Operator 1'}]},
    after_resources:{machine:[{ref:returnTask.machine_ref,label:'Machine 1'}],operator:[{ref:returnTask.operator_ref,label:'Operator 1'}]},
    before_in_scope:true,after_in_scope:true,before:originalTask,after:returnTask}]};
const returnResult={data:returnData,meta:{as_of:'2026-05-11T12:00:00',snapshot_ref:'return-read'},warnings:[]},
  returnedContexts=[];
try {
  SessionQuery.useQuery=(_read,dependencies)=>{
    const result=dependencies[0]===returnData.plan.plan_ref?returnResult:{data:{plans:[returnData.plan],page:{has_more:false}},warnings:[]};
    return {loading:false,error:null,reload:()=>{},result,shown:result};
  };
  WorkbenchPageContext.useSnapshot=value=>returnedContexts.push(JSON.parse(JSON.stringify(value)));
  const props={view:'gantt',
    initialContext:{plan_ref:returnData.plan.plan_ref},onNavigate:()=>{},renderTrial:()=>null};
  const showBaseline=tree=>h.walk(tree).find(node=>node.type==='input'&&node.props['aria-label']==='显示原安排').props.onChange({target:{checked:true}});
  const bar=(tree,task,before)=>h.walk(tree).find(node=>node.type==='button'&&node.props['data-plan-task']===task.task_ref&&!!node.props['data-before']===before);
  const inspector=tree=>h.walk(tree).find(node=>node.props.className==='plan-muted plan-inspector-kind');
  const board=tree=>h.walk(tree).find(node=>node.props['data-plan-scroll']).dom;
  const originalView=h.gantt(returnData);
  showBaseline(originalView.tree);
  bar(originalView.mounted.update(),originalTask,true).props.onClick();
  assert.equal(originalView.selections[0].task,originalTask); assert.equal(originalView.selections[0].before,true);
  // DOM 条的纵向位置只来自 GanttPresentation.barBody（样式表不再写条身 top / height）：原安排叠层条 9/8，现行安排条 7/40。
  const barBody=h.module('GanttPresentation.js').barBody, body=node=>[node.props.style.top,node.props.style.height];
  assert.deepEqual([body(bar(originalView.mounted.tree,originalTask,true)),body(bar(originalView.mounted.tree,returnTask,false))],
    [[barBody.planBaseline.y,barBody.planBaseline.height],[barBody.current.y,barBody.current.height]],'DOM bars take their inline top / height from barBody');
  assert.deepEqual([barBody.planBaseline,barBody.current].map(value=>[value.y,value.height]),[[9,8],[7,40]]);
  // On the workspace the user shows the original lane and picks the original task; the remembered context keeps its side.
  const picking=h.mount(PlanWorkspace,props); await picking.settle();
  showBaseline(picking.tree); bar(picking.update(),originalTask,true).props.onClick();
  assert.equal(bar(await picking.settle(),originalTask,true).props['aria-pressed'],true);
  const saved=returnedContexts[returnedContexts.length-1];
  assert.equal(saved.selected_task_ref,originalTask.task_ref); assert.equal(saved.selected_task_side,'before');
  picking.unmount();
  // A restored entry focus is located only when it is out of view: eight more lanes ahead of Machine 1 push originalTask
  // below the board's visible height (stub clientHeight 440).
  for (let i=5;i<=12;i++) {
    const mRef=h.reference(300+i);
    returnData.resources.push({ref:mRef,business_code:'0-M'+i,label:'0-Machine '+i});
    returnData.tasks.unshift({...returnTask,task_ref:h.reference(310+i),operation_ref:h.reference(320+i),machine_ref:mRef,machine_label:'0-Machine '+i});
  }
  // Returning mounts a new page with the saved context; its first successful read applies the saved selection.
  const restore=context=>{
    const page=h.mount(PlanWorkspace,{...props,initialContext:context});
    return {first:page.tree,settled:page.settle().then(tree=>{page.unmount();return tree;})};
  };
  const restored=restore(saved);
  assert.equal(h.walk(restored.first).find(node=>node.type==='input'&&node.props['aria-label']==='显示原安排').props.checked,true,
    'The original lane is shown before the saved selection is applied');
  const selectedPage=await restored.settled;
  assert.equal(bar(selectedPage,originalTask,true).props['aria-pressed'],true);
  assert.equal(h.text(inspector(selectedPage)),'原安排');
  assert(board(selectedPage).scrollTop>0,'The restored original task in the read scope is out of view and is located on the board');
  // 条目记下了画板滚动位置时，入口恢复的焦点不再由页面滚动画板：视口只归壳层恢复。
  const SavedBoard=pageProps=>h.runtime.React.createElement(WorkbenchPageContext.Provider,{remember(){},scrollRestored:true,savedScroll:key=>key==='plan-board',
    locateBoard:false,consumeLocateBoard(){},consumeEntry(){}},h.runtime.React.createElement(PlanWorkspace,pageProps));
  const savedBoard=h.mount(SavedBoard,{...props,initialContext:saved}), savedTree=await savedBoard.settle();
  assert.equal(h.text(inspector(savedTree)),'原安排');
  assert.equal(board(savedTree).scrollTop,0,'A saved plan-board position keeps the restored viewport even when the restored focus is out of view');
  savedBoard.unmount();
  const cleared=returnedContexts[returnedContexts.length-1];
  assert.equal(cleared.selected_task_ref,originalTask.task_ref); assert.equal(cleared.selected_task_side,'before');
  returnData.projections.baseline.items[0].before_in_scope=false;
  const outside=await restore(saved).settled;
  assert.equal(h.text(inspector(outside)),'原安排');
  assert.equal(board(outside).scrollTop,0,'An original task outside the read scope restores detail without automatic location');
  const current=await restore({...saved,selected_task_ref:returnTask.task_ref,selected_task_side:undefined}).settled;
  assert.equal(bar(current,returnTask,false).props['aria-pressed'],true);
  assert.equal(h.text(inspector(current)),'当前所选计划安排','Older contexts restore the current side');
  returnData.projections.baseline.items=[];
  const missing=await restore(saved).settled;
  assert(!inspector(missing) && !h.walk(missing).some(node=>node.props['aria-pressed']===true && node.props['data-plan-task']));
  assert(h.text(missing).includes('要恢复的原安排已不存在。'));
  const emptyContext=returnedContexts[returnedContexts.length-1];
  assert(!Object.hasOwn(emptyContext,'selected_task_ref')&&!Object.hasOwn(emptyContext,'selected_task_side'));
  returnData.plan_span.end_inclusive=true;
  const caption=PlanGanttModel.scopeCaption(returnData);
  assert(caption.includes('包含末端零工时工序'));
  Object.assign(returnData.scope,{range_start:returnData.time_scope.range_start,range_end:returnData.time_scope.range_end});
  assert(PlanGanttModel.scopeCaption(returnData).includes('不含结束时刻'));
  returnData.scope.range_start=null; returnData.scope.range_end=null; returnData.plan_span.start=returnData.plan_span.end; returnData.time_scope.range_start=returnData.plan_span.end;
  assert.equal(PlanGanttModel.scopeCaption(returnData),'计划时刻：'+PlanGanttModel.timeLabel(returnData.plan_span.end));
} finally {
  SessionQuery.useQuery=oldSessionQuery; WorkbenchPageContext.useSnapshot=oldSnapshot;
}
return true;
""")
    assert result["result"] is True


def test_plan_detail_switches_to_out_of_scope_current_arrangement() -> None:
    result = run_current_js(r"""
const PlanGanttModel=h.module('PlanGanttModel.js'), GanttGraph=h.module('GanttGraph.js'), PlanDetailsUI=h.module('PlanDetailsUI.jsx');
const data=h.fixture(), current=data.tasks[0], original={...current,plan_ref:h.reference(99),task_ref:h.reference(300)},
  moved={...current,start:'2026-05-12T08:00:00',end:'2026-05-12T10:30:00'};
data.tasks=data.tasks.slice(1); data.task_count=data.tasks.length;
Object.assign(data.scope,{range_start:'2026-05-11T08:00:00',range_end:'2026-05-11T12:00:00'});
Object.assign(data.time_scope,{range_start:data.scope.range_start,range_end:data.scope.range_end});
data.plan_span={start:data.tasks[0].start,end:moved.end};
data.projections.baseline={state:'available',items_complete:true,items:[{operation_ref:current.operation_ref,change:'changed',
  changed_fields:['start','end'],
  before_resources:{machine:[{ref:original.machine_ref,label:'Machine 1'}],operator:[{ref:original.operator_ref,label:'Operator 1'}]},
  after_resources:{machine:[{ref:moved.machine_ref,label:'Machine 1'}],operator:[{ref:moved.operator_ref,label:'Operator 1'}]},
  before_in_scope:true,after_in_scope:false,before:original,after:moved}]};
const prepared=h.prepare(PlanGanttModel,data), graph=GanttGraph.create(data.gantt_graph), before=JSON.stringify(data), selections=[];
assert(!prepared.taskIndex.has(moved.task_ref),'The current arrangement outside the scope stays out of the plotted tasks');
let selected={task:original,before:true};
const render=()=>h.render(PlanDetailsUI.TaskDetail,{data,prepared,graph,selected,renderTrial:()=>null,onSelect:(task,before)=>{
  selected={task,before}; selections.push(selected);
}});
const duration=tree=>{
  const nodes=h.walk(tree), label=nodes.findIndex(node=>node.type==='dt'&&h.text(node)==='安排时长');
  assert(label>=0 && nodes[label+1].type==='dd'); return h.text(nodes[label+1]);
};
let panel=render(); assert.equal(duration(panel),'1.00 小时');
h.walk(panel).find(node=>node.type==='button'&&h.text(node)==='查看当前安排').props.onClick({currentTarget:{}});
assert.strictEqual(selected.task,moved); assert.equal(selected.before,false);
panel=render(); assert.equal(duration(panel),'2.50 小时');
assert(h.text(panel).includes('当前安排已移出所选时间范围，仍显示完整起止时间。'));
h.walk(panel).find(node=>node.type==='button'&&h.text(node)==='查看原安排').props.onClick({currentTarget:{}});
assert.strictEqual(selected.task,original); assert.equal(selected.before,true);
assert.equal(duration(render()),'1.00 小时'); assert.equal(selections.length,2);
selected={task:data.tasks[0],before:false}; assert.equal(duration(render()),'1.00 小时');
assert.strictEqual(JSON.stringify(data),before,'Switching detail sides preserves the scoped task collection and saved comparison');
return true;
""")
    assert result["result"] is True


def test_plan_lanes_count_one_operation_once_however_many_segments() -> None:
    result = run_current_js(r"""
const PlanGantt=h.module('PlanGantt.jsx').default, PlanGanttModel=h.module('PlanGanttModel.js'), GanttGraph=h.module('GanttGraph.js');
const { DenseRow }=h.module('PlanGanttCanvas.jsx');
// 一道工序按三次报工在同一台设备上分三段实占：甘特画三条段条，泳道与画布读屏都只算这一道工序。
const data=h.fixture([['A','2026-05-11T08:00:00','2026-05-11T11:00:00']]), task=data.tasks[0];
const resource={machine:{ref:task.machine_ref,label:'Machine 1'},operator:{ref:task.operator_ref,label:'Operator 1'}};
task.occupied_segments=[['08:00','09:00'],['09:00','10:00'],['10:00','11:00']].map(([start,end])=>({start:'2026-05-11T'+start+':00',end:'2026-05-11T'+end+':00',...resource}));
const prepared=h.prepare(PlanGanttModel,data);
const gantt=h.mount(PlanGantt,{data,prepared,graph:GanttGraph.create(data.gantt_graph),asOf:'2026-05-11T12:00:00',query:'',selected:null,mode:'machine',onModeChange:()=>{},
  onSelect:()=>{},onQuery:()=>{},baselineSlice:h.slice(),graphSlice:h.slice()});
const lane=h.walk(gantt.tree).find(node=>String(node.props.className).startsWith('plan-lane'));
assert.equal(h.walk(lane).filter(node=>node.type==='button'&&node.props['data-plan-task']===task.task_ref).length,3,'Each occupied segment draws its own bar');
assert(h.text(h.walk(lane).find(node=>node.props.className==='plan-resource-meta')).includes('1 道工序'),'The lane counts the operation once');
const model=PlanGanttModel.layoutPrepared(PlanGanttModel.selectPrepared(PlanGanttModel.groupPrepared(prepared,'machine')),1000), row=model.rows[0];
const dense=h.render(DenseRow,{row,items:row.items,model,width:1000,viewport:1000,left:0,printing:false,printNumbers:new Map(),selectedRef:null,selectedBefore:false,
  selectedSegment:null,active:{related:new Set(),critical:new Set(),target:null},deliveryRisks:prepared.deliveryRisks,onSelect:()=>{},onStep:()=>{},onPointer:()=>{}});
assert.equal(row.items.length,3); assert.equal(dense.props['aria-label'],'Machine 1，1 道安排','The dense canvas names one arrangement');
gantt.unmount();
return true;
""")
    assert result["result"] is True


def test_plan_gantt_states_why_occupancy_and_segments_fell_back() -> None:
    result = run_current_js(r"""
const PlanGantt=h.module('PlanGantt.jsx').default, PlanGanttModel=h.module('PlanGanttModel.js'), GanttGraph=h.module('GanttGraph.js');
const render=data=>h.walk(h.render(PlanGantt,{data,prepared:h.prepare(PlanGanttModel,data),graph:GanttGraph.create(data.gantt_graph),asOf:'2026-05-11T12:00:00',
  query:'',selected:null,mode:'machine',onModeChange:()=>{},onSelect:()=>{},onQuery:()=>{},baselineSlice:h.slice(),graphSlice:h.slice()}));
const notes=nodes=>nodes.filter(node=>String(node.props.className).includes('wb-issues')).map(node=>h.text(node));
assert.deepEqual(notes(render(h.fixture())),[],'An available occupancy adds no fallback note');
// 报工条数超上限时执行种子的实占段读不出来：负荷投影不可用，甘特按整道工序成条，并在工具栏下写出后端给的原因。
const fallback=h.fixture(), message='要读的班表或设备人员记录超过上限。请缩小时间范围后重试。';
fallback.projections.occupancy={state:'unavailable',plan_ref:fallback.plan.plan_ref,time_scope:fallback.time_scope,basis:'selected_plan_only',resources:[],
  issues:[{code:'calendar_fact_limit',message}],segments_complete:false};
assert.deepEqual(notes(render(fallback)),[message]);
return true;
""")
    assert result["result"] is True


def test_baseline_only_segment_resources_keep_their_names_on_the_paged_comparison() -> None:
    result = run_current_js(r"""
const PlanGanttModel=h.module('PlanGanttModel.js'), M=PlanGanttModel;
// 已结案批次只在历史原安排里出现：它的第二段实占落在一台不在工作区资源目录里的设备上，对照明细按需分页读到。
const data=h.fixture(), current=data.tasks[0], retired={ref:h.reference(250),label:'Retired Lathe'};
const operator={ref:current.operator_ref,label:'Operator 1'};
const original={...current,plan_ref:h.reference(99),task_ref:h.reference(300),operation_ref:h.reference(301),batch_id:'B-CLOSED',
  start:'2026-05-11T06:00:00',end:'2026-05-11T08:00:00',occupied_segments:[
    {start:'2026-05-11T06:00:00',end:'2026-05-11T07:00:00',machine:{ref:current.machine_ref,label:'Machine 1'},operator},
    {start:'2026-05-11T07:00:00',end:'2026-05-11T08:00:00',machine:retired,operator}]};
data.projections.baseline={state:'available',items_complete:false,item_count:1,items:[]};
const items=[{operation_ref:original.operation_ref,change:'removed',changed_fields:[],
  before_resources:{machine:[{ref:current.machine_ref,label:'Machine 1'},retired],operator:[operator]},
  after_resources:{machine:[],operator:[]},before:original,after:null,before_in_scope:true,after_in_scope:false}];
assert(!data.resources.some(row=>row.ref===retired.ref),'The workspace directory does not know the retired machine');
const taskFacts=M.prepareTasks(data), first=M.prepareBaseline(data,taskFacts);
assert.equal(first.baselineLoaded,false); assert.strictEqual(first.labels,taskFacts.labels,'Before the page arrives the directory is the workspace one');
const facts=M.combinePrepared(taskFacts,M.prepareBaseline(data,taskFacts,items),M.prepareOccupancy(data,null));
assert.equal(facts.labels.get(retired.ref),'Retired Lathe'); assert.equal(facts.labels.get(current.machine_ref),'Machine 1','The workspace directory entry stays');
const layout=M.layoutPrepared(M.selectPrepared(M.groupPrepared(facts,'machine'),'retired lathe',false,true,facts,M.groupBaseline(facts,'machine')),1000);
const row=layout.rows.find(row=>row.before&&row.id===retired.ref);
assert(row,'Searching the real name finds the original arrangement on the retired machine');
assert.equal(row.label,'Retired Lathe'); assert.deepEqual(row.items.map(item=>[item.task.task_ref,item.segIndex]),[[original.task_ref,1]]);
assert(M.taskTitle(original,1).includes('Retired Lathe / Operator 1'),'The segment tooltip names the retired machine');
return true;
""")
    assert result["result"] is True


def test_formal_archive_detail_renders_full_saved_execution() -> None:
    """真实正式归档详情保留布尔完整性、空值、零计数和全部执行字段。"""
    payload = json.loads((Path(__file__).parent / "fixtures/admission_official_detail.json").read_text(encoding="utf-8"))
    result = run_current_js(r"""
const RunCandidateControls=h.module('RunCandidateControls.jsx'), RunCandidateModel=h.module('RunCandidateModel.js'),
  RunCandidateGantt=h.module('RunCandidateGantt.jsx').default;
const data=sourceData.data, before=JSON.stringify(data);
const task=data.tasks.find(row=>row.operation_ref==='33c238b3b8fe4c22dea83d88040a2babe5dbab3b83e851f7');
assert(task && task.execution_at_generation.records_complete===false && task.execution_at_generation.quantity_complete===false);
const detail=h.render(RunCandidateControls.Detail,{data,prepared:h.prepare(RunCandidateModel,data),task,onRelated:()=>{},onCollapse:()=>{}});
const nodes=h.walk(detail), facts=new Map(nodes.filter(node=>node.type==='div').map(node=>{
  const children=Array.isArray(node.children)?node.children.flat(Infinity):[node.children];
  return [children.find(child=>child&&child.type==='dt'),children.find(child=>child&&child.type==='dd')];
}).filter(([label,value])=>label&&value).map(([label,value])=>[h.text(label),h.text(value)]));
for (const [label,value] of Object.entries({
  '报工记录资料':'不完整','完成数量资料':'不完整','执行状态':'待报工','数据质量':'不完整',
  '目标数量':'7','已知完成数量':'0','剩余数量':'7','完成数量缺失记录数':'0','数量计算方式':'批',
  '最早实际开工时间':'保存时未记录最早实际开工时间。','确认完工时间':'保存时未记录确认完工时间。','完成依据':'保存时未记录完成依据。'
})) assert.equal(facts.get(label),value,label);
assert(nodes.some(node=>node.type==='summary'&&h.text(node)==='排产时的开工和完工记录'));
assert.equal(facts.get('本工序目标量'),'7'); assert.equal(facts.get('归档整批量'),'7','The formal reference names its whole-batch quantity as the candidate does');
assert(nodes.every(node=>node.type!=='dt'||h.text(node)), 'Every saved execution field has a business label');
assert.strictEqual(JSON.stringify(data),before,'Detail formatting preserves all saved business facts');
const emptyBaseline={enabled:false,result:null,retainedResult:null,error:null,busy:false,toggle(){},retry(){}};
for (const [workspace,label,subject] of [[data,'正式归档','正式计划'],[{...data,reference:undefined,generation:{...data.generation,algorithm:{mode_label:'快速计算',strategy_label:'优先级优先'}}},'新安排','候选']]) {
  const gantt=h.render(RunCandidateGantt,{data:workspace,prepared:h.prepare(RunCandidateModel,workspace),query:'',selected:task,selectedSegment:null,baselineSelected:null,locateRequest:null,onConsumeLocate:()=>{},canCompare:false,changedOps:new Set(),baseline:emptyBaseline,changedOnly:false,onChangedOnlyChange:()=>{},onQuery:()=>{},onSelect:()=>{},onBaselineSelect:()=>{},expanded:false,onToggleExpanded:()=>{},subject});
  const rendered=h.walk(gantt), kind=rendered.find(node=>node.props.className==='rc-lane-kind');
  const lane=rendered.find(node=>node.type==='canvas'&&node.props['data-candidate-lane']);
  const heading=rendered.find(node=>node.props.className==='rc-lane-label');
  assert(kind && lane && heading);
  assert.equal(h.text(kind),label); assert(lane.props['aria-label'].includes('，'+label+'，'));
  assert(heading.props.title.endsWith(' · '+label),'The visible lane and accessible name use the same saved identity');
}
return true;
""", payload)
    assert result["result"] is True
