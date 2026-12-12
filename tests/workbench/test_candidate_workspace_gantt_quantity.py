"""真实候选工作区的 HTTP 响应原样送进候选详情与甘特：本工序目标量与归档整批量各写各的数。"""

from tests._support.gantt_current_js import run_current_js
from tests.workbench.piece_adoption_support import split
from tests.workbench.run_candidate_support import api, compute, read
from tests.workbench.run_candidate_support import candidate_case as candidate_case  # noqa: F401


def test_real_candidate_workspace_renders_piece_target_and_archived_batch_quantities(candidate_case) -> None:
    """真实分件候选：三件、每件两道分件工序、首尾共同工序。候选工作区 HTTP 响应原样交给详情与甘特：本工序目标量取生成时
    执行的目标量，归档整批量取同次归档的批次数量（core/services/workbench/facts/candidate_facts.py 的
    base_operation_labels），分件工序写 1 / 3，共同工序写 3 / 3，两个数不串。"""
    case = candidate_case
    split(case)
    _, refs = compute(case)
    client, _ = api(case)
    payload = read(client, "/candidates/" + refs[0] + "/workspace")
    result = run_current_js(r"""
const RunCandidateControls=h.module('RunCandidateControls.jsx'), RunCandidateModel=h.module('RunCandidateModel.js'),
  RunCandidateGantt=h.module('RunCandidateGantt.jsx').default;
const data=sourceData.data, before=JSON.stringify(data), prepared=h.prepare(RunCandidateModel,data);
const piece=data.tasks.find(row=>row.piece_id==='item-A'&&row.sequence===20);
const common=data.tasks.find(row=>row.piece_id===null&&row.sequence===10);
assert(piece&&common,'The real candidate arranges the piece and the common operations');
for (const [task,quantity,basis] of [[piece,1,'piece'],[common,3,'batch']]) {
  assert.equal(task.quantity,quantity); assert.equal(task.batch_quantity,3);
  assert.equal(task.execution_at_generation.target_basis,basis); assert.equal(task.execution_at_generation.target_quantity,quantity);
  const nodes=h.walk(h.render(RunCandidateControls.Detail,{data,prepared,task,onCollapse:()=>{},onRelated:()=>{}}));
  const fact=label=>h.text(nodes.slice(nodes.findIndex(node=>node.type==='dt'&&h.text(node)===label)).find(node=>node.type==='dd'));
  assert.equal(fact('本工序目标量'),String(quantity)); assert.equal(fact('归档整批量'),'3');
  // 甘特泳道的读屏说明写出所选工序的悬停标题（RunCandidateGantt 的 describe → RunCandidateModel.title）。
  const emptyBaseline={enabled:false,result:null,retainedResult:null,error:null,busy:false,toggle(){},retry(){}};
  const gantt=h.walk(h.render(RunCandidateGantt,{data,prepared,query:'',selected:task,selectedSegment:null,baselineSelected:null,locateRequest:null,onConsumeLocate:()=>{},canCompare:false,changedOps:new Set(),baseline:emptyBaseline,changedOnly:false,onChangedOnlyChange:()=>{},onQuery:()=>{},onSelect:()=>{},onBaselineSelect:()=>{},expanded:false,onToggleExpanded:()=>{},subject:'候选'}));
  const label='本工序目标量：'+quantity+' · 归档整批量：3';
  assert(gantt.some(node=>node.type==='canvas'&&node.props['data-candidate-lane']&&node.props['aria-label'].includes(label)),label);
}
assert.strictEqual(JSON.stringify(data),before,'Rendering keeps the workspace response unchanged');
return true;
""", payload)
    assert result["result"] is True
