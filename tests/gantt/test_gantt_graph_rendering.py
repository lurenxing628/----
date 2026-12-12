"""Shipped plan and candidate components keep hover and selection wired to edges."""

from tests._support.gantt_current_js import run_current_js


def test_actual_critical_chain_reuses_prepared_nodes_across_renders():
    result = run_current_js(r"""
const GanttGraph=h.module('GanttGraph.js'), ActualGanttControls=h.module('ActualGanttControls.jsx');
const data=h.processFixture(), index=GanttGraph.create(data.gantt_graph), located=[];
const expected=data.gantt_graph.critical_task_refs.slice();
Object.defineProperty(data.gantt_graph,'nodes',{get(){throw Error('Critical-chain rendering must consume the prepared node index');}});
for (const items of [data.tasks.map(task=>({task})),[],data.tasks.slice(0,1).map(task=>({task}))]) {
  const tree=h.render(ActualGanttControls.Chain,{index,model:{shownRefs:new Set(items.map(item=>item.task.task_ref))},onLocate:ref=>located.push(ref)});
  const buttons=h.walk(tree).filter(node=>node.props['data-chain-node']);
  assert.deepEqual(buttons.map(node=>node.props['data-chain-node']),expected);
  for (const button of buttons) {
    const node=index.nodes.get(button.props['data-chain-node']);
    assert(h.text(button).includes(node.batch_id));
    assert(h.text(button).includes(node.process_label));
  }
  assert.equal(h.walk(tree).filter(node=>node.props['data-chain-edge-reason']).length,index.graph.critical_edges.length);
  buttons[0].props.onClick({currentTarget:{}});
  assert.equal(located.at(-1),expected[0]);
  if (!items.length) assert(buttons.every(button=>h.text(button).includes('当前视图外')));
}
return true;
""")
    assert result["result"] is True


def test_shipped_gantts_highlight_complete_route_on_hover_and_keep_clicked_route():
    result = run_current_js(r"""
const GanttGraph=h.module('GanttGraph.js');
const plan=h.processFixture();
const candidate={tasks:plan.tasks.map(task=>({...task,row_ref:task.task_ref,batch_ref:h.reference(300),batch_label:task.batch_id,
  machine:{ref:task.machine_ref,label:'Machine 1'},operator:{ref:task.operator_ref,label:'Operator 1'},supplier:null,
  occupied_machine_refs:[task.machine_ref].filter(Boolean),occupied_operator_refs:[task.operator_ref].filter(Boolean),occupied_segments:[],
  source:'internal',data_gaps:[]})),task_count:plan.task_count,task_span:plan.plan_span,candidate_span:plan.plan_span,unplanned_operations:[],time_scope:{range_start:null,range_end:null,time_basis:'factory_local'},
  delivery_risks:{items:[]},candidate:{label:'测试候选'},
  generation:{algorithm:{mode_label:'测试算法',strategy_label:null},baseline:{version:1,captured_at:'2026-05-11T08:00:00'}},
  gantt_graph:{...plan.gantt_graph,scope:'full_candidate'}};
for (const isCandidate of [false,true]) {
  const component=isCandidate?'RunCandidateGantt':'PlanGantt', data=isCandidate?candidate:plan;
  const model=h.module(isCandidate?'RunCandidateModel.js':'PlanGanttModel.js');
  const Component=h.module(component+'.jsx').default;
  const emptyBaseline={enabled:false,result:null,retainedResult:null,error:null,busy:false,toggle(){},retry(){}};
  const choices=[], props={data,prepared:h.prepare(model,data),...(isCandidate?{subject:'候选',canCompare:false,changedOps:new Set(),baseline:emptyBaseline,changedOnly:false,onChangedOnlyChange:()=>{},onBaselineSelect:()=>{},selectedSegment:null,baselineSelected:null,locateRequest:null,onConsumeLocate:()=>{},expanded:false,onToggleExpanded:()=>{}}:{graph:GanttGraph.create(data.gantt_graph),baselineSlice:h.slice(),graphSlice:h.slice(),mode:'machine',onModeChange:()=>{}}),query:'',selected:null,onSelect:(task,before)=>choices.push(isCandidate?task:{task,before}),
    onQuery:()=>{},asOf:'2026-05-11T12:00:00'};
  const edges=tree=>h.walk(tree).filter(node=>node.props['data-gantt-edge']);
  const gantt=h.mount(Component,props);
  let tree=gantt.tree;
  assert.equal(edges(tree).length,0,component+' starts with clear critical marks and no global lines');
  assert(h.walk(tree).some(node=>node.props.className==='wb-gantt-route-caption'),'The hover caption reserves its slot before interaction');
  assert(h.walk(tree).some(node=>node.type==='button'&&h.text(node.children)==='清除工艺聚焦'&&node.props.disabled),'The clear action reserves its slot before interaction');
  if (!isCandidate) assert.equal(h.walk(tree).filter(node=>node.props['data-gantt-critical']).length,3);
  // 候选泳道画布与正式甘特 DOM 行的轨道都按绘制几何命中指针下的条（正式甘特的条按钮不接指针）。
  const target=tree=>isCandidate?h.walk(tree).find(node=>node.props['data-candidate-lane']):
    h.walk(tree).find(node=>node.props.className==='plan-track'&&h.walk(node).some(child=>child.props['data-plan-task']===data.tasks[1].task_ref));
  const bar=!isCandidate&&h.walk(tree).find(node=>node.type==='button'&&node.props['data-plan-task']===data.tasks[1].task_ref);
  const track={getBoundingClientRect:()=>({left:0,top:0}),closest:()=>null};
  const pointer=isCandidate?{clientX:300,clientY:20}:{clientX:bar.props.style.left+bar.props.style.width/2,clientY:20,currentTarget:track,target:track};
  target(tree).props.onMouseMove(pointer);
  // The pointer reaches the owning gantt: its route caption and related lines follow the hovered task.
  tree=gantt.update();
  assert.equal(edges(tree).filter(node=>node.props['data-gantt-edge-kind']==='related').length,2);
  assert(h.text(tree).includes('完整工艺')&&h.text(tree).includes('3 道'));
  if (!isCandidate) assert.equal(h.walk(tree).filter(node=>node.props['data-gantt-related']).length,3);
  target(tree).props.onClick(pointer);
  assert.equal(choices.length,1);
  // After the mouse leaves, the persisted selection owns the route.
  target(gantt.update()).props.onMouseLeave();
  tree=gantt.render({...props,selected:choices[0]});
  assert.equal(edges(tree).filter(node=>node.props['data-gantt-edge-kind']==='related').length,2);
  if (!isCandidate) assert.equal(h.walk(tree).filter(node=>node.props['data-gantt-related']).length,3);
}
return true;
""")
    assert result["result"] is True


def test_printed_gantt_connections_travel_with_each_paginating_row():
    result = run_current_js(r"""
const GanttGraph=h.module('GanttGraph.js'), WorkbenchControls=h.module('WorkbenchControls.jsx');
const plan=h.processFixture();
plan.tasks.forEach((task,index)=>task.machine_ref=h.reference(200+index));
plan.resources=plan.tasks.map((task,index)=>({ref:task.machine_ref,label:'Machine '+index,business_code:'M'+index}));
const candidate={tasks:plan.tasks.map(task=>({...task,row_ref:task.task_ref,batch_ref:h.reference(300),batch_label:task.batch_id,
  machine:{ref:task.machine_ref,label:'Machine'},operator:{ref:task.operator_ref,label:'Operator'},supplier:null,
  occupied_machine_refs:[task.machine_ref].filter(Boolean),occupied_operator_refs:[task.operator_ref].filter(Boolean),occupied_segments:[],
  source:'internal',data_gaps:[]})),task_count:plan.task_count,task_span:plan.plan_span,candidate_span:plan.plan_span,unplanned_operations:[],time_scope:{range_start:null,range_end:null,time_basis:'factory_local'},
  delivery_risks:{items:[]},candidate:{label:'测试候选'},
  generation:{algorithm:{mode_label:'测试算法',strategy_label:null},baseline:{version:1,captured_at:'2026-05-11T08:00:00'}},
  gantt_graph:{...plan.gantt_graph,scope:'full_candidate'}};
const original=WorkbenchControls.usePrintLayout;
try {
  WorkbenchControls.usePrintLayout=()=>true;
  for (const isCandidate of [false,true]) {
    const data=isCandidate?candidate:plan, task=data.tasks[1];
    const Component=h.module(isCandidate?'RunCandidateGantt.jsx':'PlanGantt.jsx').default;
    const model=h.module(isCandidate?'RunCandidateModel.js':'PlanGanttModel.js');
    const emptyBaseline={enabled:false,result:null,retainedResult:null,error:null,busy:false,toggle(){},retry(){}};
    const tree=h.render(Component,{
      data,prepared:h.prepare(model,data),...(isCandidate?{subject:'候选',canCompare:false,changedOps:new Set(),baseline:emptyBaseline,changedOnly:false,onChangedOnlyChange:()=>{},onBaselineSelect:()=>{},selectedSegment:null,baselineSelected:null,locateRequest:null,onConsumeLocate:()=>{},expanded:false,onToggleExpanded:()=>{}}:{graph:GanttGraph.create(data.gantt_graph),baselineSlice:h.slice(),graphSlice:h.slice(),mode:'machine',onModeChange:()=>{}}),query:'',selected:isCandidate?task:{task,before:false},onSelect:()=>{},onQuery:()=>{},asOf:'2026-05-11T12:00:00'});
    const nodes=h.walk(tree), rows=nodes.filter(node=>String(node.props.className||'').split(/\s+/).includes(isCandidate?'rc-lane':'plan-lane'));
    const slices=nodes.filter(node=>node.props['data-gantt-graph-lines']);
    assert.equal(rows.length,3); assert.equal(slices.length,rows.length,'Printing must not keep an independently paginating whole-chart SVG');
    rows.forEach((row,index)=>{
      const local=h.walk(row).filter(node=>node.props['data-gantt-graph-lines']);
      assert.equal(local.length,1,'Each naturally paginating row owns its connection slice');
      const slice=local[0], box=slice.props.viewBox.split(' ').map(Number);
      assert.deepEqual(box,[0,index*56,640,56]);
      assert.equal(slice.props.style.top,0);
      const edges=h.walk(slice).filter(node=>node.props['data-gantt-edge']);
      assert.equal(edges.length,index===1?2:1,'A slice only contains edges intersecting this row');
      assert(edges.every(edge=>!String(edge.props.d).includes('NaN')));
    });
  }
} finally { WorkbenchControls.usePrintLayout=original; }
return true;
""")
    assert result["result"] is True


def test_plan_gantt_source_names_plan_versions_and_adoption_source():
    result = run_current_js(r"""
const { PlanGanttSource }=h.module('PlanGantt.jsx'), PlanGanttModel=h.module('PlanGanttModel.js');
const plan=h.processFixture();
const source=data=>h.text(h.walk(h.render(PlanGanttSource,{data})).find(node=>node.props['data-gantt-comparison-source']));
// 首版正式计划没有上一版可对照：原安排一行写出后端给的原因。
plan.projections.baseline.reason='这是首版正式计划，没有上一版可供对比。';
let text=source(plan);
assert(text.includes('当前安排：正式计划 · 正式采用方案 · v5，采用算法生成的候选「候选 A」；算法：快速计算 · 优先级优先。'),text);
assert(text.includes('原安排：这是首版正式计划，没有上一版可供对比。'),text);
plan.projections.baseline={state:'available',basis:'official_base',items:[],item_count:1,items_complete:false,
  baseline_plan:{plan_ref:h.reference(99),kind:'official',version:4,is_current_official:false,display_name:'正式采用方案'}};
const taskFacts=PlanGanttModel.prepareTasks(plan);
assert.equal(PlanGanttModel.prepareBaseline(plan,taskFacts).baselineLoaded,false);
text=source(plan);
assert(text.includes('原安排：正式计划 · 正式采用方案 · v4，提交该次试排时自动保存。'),text);
// 采用保存的试调方案：没有算法摘要，原安排是创建试调时自动保存的那一版（plan/projection.py build_plan_provenance）。
const trialPlan={...plan,provenance:{...plan.provenance,source_kind:'trial_adoption',source_ref:h.reference(302),source_label:'试调方案 B',run_ref:null,algorithm:null,
  baseline:{...plan.provenance.baseline,kind:'trial_creation_official'}}};
text=source(trialPlan);
assert(text.includes('当前安排：正式计划 · 正式采用方案 · v5，采用保存的试调方案「试调方案 B」。'),text);
assert(text.includes('原安排：正式计划 · 正式采用方案 · v4，创建该次试调时自动保存。'),text);
return true;
""")
    assert result["result"] is True


def test_field_detail_keeps_positive_microsecond_interval_distinct_from_point():
    result = run_current_js(r"""
const FieldDetail=h.module('FieldDetail.jsx').default;
const ref=h.reference(100),snapshot='f'.repeat(32),task={task_ref:ref,plan_ref:ref,operation_ref:ref,
  planned_start:'2026-10-12T08:00:00.000001',planned_end:'2026-10-12T08:00:00.000002',
  piece_id:null,quantity:1,batch_quantity:1,quantity_basis:'run_admission',quantity_reason:null,batch_id:'B1',operation_label:'精加工',
  execution:{operation_ref:ref,comparison_task_ref:ref,execution_state:'unreported',data_quality:'complete',target_quantity:1,
    known_completed_quantity:0,remaining_quantity:1,records_complete:true,quantity_complete:false,unknown_record_count:0,
    data_gaps:[],reports:[],voided_reports:[],write_context:{write_token:null,capabilities:{},blocked_reasons:[]},completion_basis:null}};
// The detail read answers at the network: FieldAPI, transport and FieldContract.detail check the envelope.
h.serve({['POST /api/workbench/v1/execution/tasks/'+ref]:()=>h.route.envelope({task:h.clone(task)},{snapshot_ref:snapshot,as_of:'2026-10-12T08:00:00'})});
const props={taskRef:ref,scope:{},snapshot,command:h.commandStub({phase:'idle',busy:false}),taskOutOfScope:false,reportRetired:false,onTaskStatus(){},isCurrentOfficial:false,refreshing:false,progress:{locked:false}}, detail=h.mount(FieldDetail,props);
h.walk(await detail.settle()).find(node=>node.type==='button'&&h.text(node)==='作业时间线').props.onClick({currentTarget:{},preventDefault(){}});
let nodes=h.walk(detail.update()),bar=nodes.find(node=>node.props.className==='field-timeline-bar planned');
assert(bar,'A positive interval must render the actual planned bar');
assert(Number.isFinite(parseFloat(bar.props.style.left))); assert(Number.isFinite(parseFloat(bar.props.style.width)));
assert(parseFloat(bar.props.style.width)>0,'Sub-millisecond positive duration must not collapse into zero width');
assert(nodes.filter(node=>node.props.className==='wb-gantt-axis-band').every(node=>Number.isFinite(node.props.style.left)&&Number.isFinite(node.props.style.width)));
task.planned_end=task.planned_start;
Object.assign(task,{event_kind:'point',duration_seconds:0,occupies_resources:false});
detail.render({...props,snapshot:'e'.repeat(32)}); nodes=h.walk(await detail.settle());
assert(nodes.some(node=>node.props['data-field-point']==='plan'));
assert(!nodes.some(node=>node.props.className==='field-timeline-bar planned'),'A real point keeps the existing marker contract');
return true;
""")
    assert result["result"] is True


def test_gantt_graph_controls_disable_incomplete_graph_and_never_fabricate_zero_critical_tasks():
    result = run_current_js(r"""
const PlanGantt=h.module('PlanGantt.jsx').default, PlanGanttModel=h.module('PlanGanttModel.js'), GanttGraph=h.module('GanttGraph.js');
const full=h.processFixture();
const incomplete={...full,gantt_graph:{...full.gantt_graph,nodes:[],node_count:full.gantt_graph.nodes.length,
  nodes_complete:false,critical_task_refs:[],critical_edges:[]}};
const props=(data,extra={})=>({
  data,prepared:h.prepare(PlanGanttModel,data),graph:GanttGraph.create(data.gantt_graph),query:'',selected:null,onSelect:()=>{},onQuery:()=>{},
  asOf:'2026-05-11T12:00:00',baselineSlice:h.slice(),graphSlice:h.slice(),mode:'machine',onModeChange:()=>{},...extra});
const tools=tree=>h.walk(tree).find(node=>node.props.className==='wb-gantt-graph-tools');
const checkbox=tree=>h.walk(tools(tree)).find(node=>node.type==='input'&&node.props.type==='checkbox');
// The user turns the chain lines on while the graph is complete; later reads of the same gantt may carry an incomplete graph.
const gantt=h.mount(PlanGantt,props(full)), renderPlan=(data,extra)=>gantt.render(props(data,extra));
checkbox(gantt.tree).props.onChange({target:{checked:true}});
assert.equal(checkbox(gantt.update()).props.checked,true);

let tree=renderPlan(incomplete);
assert.equal(checkbox(tree).props.disabled,true);
assert.equal(checkbox(tree).props.checked,false);
assert(!h.text(tools(tree)).includes('0 道关键任务'));
assert(h.text(tools(tree)).includes('关键链与工序关联未加载'));
assert(h.text(tools(tree)).includes('关键链与工序关联未加载。'));

tree=renderPlan(incomplete,{graphSlice:h.slice({loading:true})});
assert.equal(checkbox(tree).props.disabled,true);
assert(!h.text(tools(tree)).includes('0 道关键任务'));
assert(h.text(tools(tree)).includes('关键链与工序关联加载中…'));
assert(h.text(tools(tree)).includes('正在加载关键链与工序关联…'));

let graphRetries=0;
tree=renderPlan(incomplete,{graphSlice:h.slice({error:new Error('图读取失败'),request:()=>graphRetries++})});
assert.equal(checkbox(tree).props.disabled,true);
assert(!h.text(tools(tree)).includes('0 道关键任务'));
assert(h.text(tools(tree)).includes('关键链与工序关联读取失败'));
assert(h.text(tools(tree)).includes('工序关联读取失败，请重试加载。'));
h.walk(tree).find(node=>node.type==='button'&&h.text(node)==='重试加载工序关联').props.onClick({currentTarget:{}});
assert.equal(graphRetries,1,'The graph retry action re-requests the graph slice');

tree=renderPlan(full);
assert.equal(checkbox(tree).props.disabled,false);
assert.equal(checkbox(tree).props.checked,true);
assert(h.text(tools(tree)).includes(full.gantt_graph.critical_task_refs.length+' 道关键任务'));
return true;
""")
    assert result["result"] is True
