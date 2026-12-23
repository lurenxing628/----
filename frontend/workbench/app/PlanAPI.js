import APSWorkbenchTransport from './shared/network/transport.js';
import APSPlanContract from './PlanContract.js';

async function catalog(scope = {}, signal) {
  const query = APSPlanContract.catalogScope(scope);
  return APSWorkbenchTransport.read('/api/workbench/v1/plans', query, { signal, timeout: 20000 });
}
// 工作区首包只说明工序没读全（tasks_complete），不带分页元数据：从第 2 页起、钉住首包快照续读，之后按 /tasks 返回的 page.has_more 决定是否再读。
async function loadRemainingTasks(planRef, first, query, signal) {
  const T = APSWorkbenchTransport,
    tasks = first.data.tasks.slice();
  for (let page = 2, more = true; more; page++) {
    const pageQuery = { ...query, snapshot_ref: first.meta.snapshot_ref, page, size: 5000 };
    const next = await T.read('/api/workbench/v1/plans/' + planRef + '/tasks', pageQuery, { signal, timeout: 20000 });
    tasks.push(...next.data.tasks);
    more = next.data.page.has_more;
  }
  return { ...first, data: { ...first.data, tasks, tasks_complete: true } };
}
async function completeTasks(first, scope = {}, signal) {
  const planRef = first.data.plan.plan_ref,
    query = APSPlanContract.workspaceScope(planRef, scope);
  return loadRemainingTasks(planRef, first, query, signal);
}
async function workspace(planRef, scope = {}, signal, { includeAllTasks = true } = {}) {
  const C = APSPlanContract,
    T = APSWorkbenchTransport,
    query = C.workspaceScope(planRef, scope);
  const first = await T.read('/api/workbench/v1/plans/' + planRef + '/workspace', query, { signal, timeout: 20000 });
  if (includeAllTasks && first.data.tasks_complete === false) return loadRemainingTasks(planRef, first, query, signal);
  return first;
}
async function ganttGraph(planRef, scope, signal) {
  const query = APSPlanContract.snapshotScope(planRef, scope);
  return APSWorkbenchTransport.read('/api/workbench/v1/plans/' + planRef + '/gantt-graph', query, {
    signal,
    timeout: 20000,
  });
}
async function capacity(planRef, scope, signal) {
  const query = APSPlanContract.snapshotScope(planRef, scope);
  return APSWorkbenchTransport.read('/api/workbench/v1/plans/' + planRef + '/capacity', query, {
    signal,
    timeout: 20000,
  });
}
async function baseline(planRef, scope, signal) {
  const C = APSPlanContract,
    T = APSWorkbenchTransport,
    query = C.baselineScope(planRef, scope);
  const first = await T.read('/api/workbench/v1/plans/' + planRef + '/baseline', query, { signal, timeout: 20000 });
  const firstData = first.data;
  let items = firstData.items;
  for (let page = 2; page <= firstData.page.pages; page++) {
    const next = await T.read(
      '/api/workbench/v1/plans/' + planRef + '/baseline',
      { ...query, page },
      { signal, timeout: 20000 },
    );
    if (items === firstData.items) items = items.slice();
    items.push(...next.data.items);
  }
  const { page: _page, ...rest } = firstData;
  return { ...first, data: { ...rest, items, items_complete: firstData.state === 'available' } };
}
async function exportPlan(planRef, scope, signal) {
  // 附件、文件类型与魔数、文件名及其后缀都由 transport.download 核对。
  const T = APSWorkbenchTransport,
    query = APSPlanContract.exportScope(planRef, scope);
  return T.download('/api/workbench/v1/plans/' + planRef + '/export', query, {
    signal,
    timeout: 20000,
    types: [T.types[query.format]],
  });
}
const APSPlanAPI = { catalog, workspace, completeTasks, ganttGraph, capacity, baseline, export: exportPlan };
export { APSPlanAPI, catalog, workspace, completeTasks, ganttGraph, capacity, baseline, exportPlan as export };
export default APSPlanAPI;
