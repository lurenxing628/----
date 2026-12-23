import ActualGanttContract from './ActualGanttContract.js';
import APSWorkbenchTransport from './shared/network/transport.js';

// 范围（含批次列表）放在 POST 请求体里读：批次多时查询串会超出请求行长度。
// scope 是 ActualGanttWorkspace 给出的请求范围：已在入口与 apply 经 ActualGanttContract.scope 准入一次的页面范围叠上所读计划的 plan_ref
// （页面范围没选计划时，叠当次查询从计划目录解析出的当前正式计划）。这里不再准入，直接发送。
async function load(scope, signal) {
  const C = ActualGanttContract;
  return C.workspace(
    await APSWorkbenchTransport.preview('/api/workbench/v1/actual-gantt', scope, { signal, timeout: 20000 }),
  );
}
// 附件、CSV 类型与魔数、文件名及其后缀都由 transport.download 核对；
// scope 同样是已准入的页面范围叠上所读计划的 plan_ref（没选计划时取当前结果所读的计划），options 由该受控调用方构造，这里直接发送。
async function exportGantt(scope, options, signal) {
  const T = APSWorkbenchTransport;
  return T.download(
    '/api/workbench/v1/actual-gantt/export',
    {},
    {
      signal,
      timeout: 60000,
      types: [T.types.csv],
      body: { ...scope, ...options },
    },
  );
}
const ActualGanttAPI = { load, export: exportGantt };
export { ActualGanttAPI, load, exportGantt as export };
export default ActualGanttAPI;
