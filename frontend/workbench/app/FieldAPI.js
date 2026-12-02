import APSResourceAPI from './resource-api.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import { failure, ref48 } from './shared/contract/kit.js';

function initial(value = {}) {
  const scope = { ...(value.scope || {}) };
  delete scope.snapshot_ref;
  return { ...scope, ...(value.plan_ref ? { plan_ref: value.plan_ref } : {}),
    task_ref: value.task_ref, operation_ref: value.operation_ref,
    page: value.table ? value.table.page : undefined, size: value.table ? value.table.size : 20 };
}
async function readView(input, signal) {
  const result = await list(input, signal);
  // 恢复的浏览位置记着原任务所在页：给排在它前面的任务报工后，原任务仍在筛选里却挪了页；后端按任务定位到新页，这里不悄悄换页。
  if (input.task_ref && input.page !== undefined && result.data.page.number !== input.page)
    throw failure('原任务所在页已变化，没有切换到其他页。');
  return result;
}
const api = APSResourceAPI.forNamespace('execution');
function target(group, ref) { if (!ref48(ref)) throw failure('报工或任务编号无效。'); return 'execution/' + group + '/' + ref; }
// 现场范围（含批次列表）、翻页与定位都放在 POST 请求体里读：批次多时查询串会超出请求行长度。
function list(scope, signal) { return api.preview('execution/tasks', scope, signal); }
const FieldAPI = {
  initial, readView, list,
  detail(ref, scope, signal) { return api.preview(target('tasks', ref), scope, signal); },
  previewVoid(ref, input, signal) { return api.preview(target('reports', ref) + '/void-preview', { input }, signal); },
  previewFile(file, scope, snapshot, signal) {
    const body = new FormData(); body.set('file', file); body.set('scope', JSON.stringify(scope)); body.set('snapshot_ref', snapshot);
    return api.preview('execution/files/preview', body, signal);
  },
  download(mode, scope, snapshot, signal) { return api.download('execution/files/' + mode, {}, signal, { types: [APSWorkbenchTransport.types.xlsx], body: { ...scope, snapshot_ref: snapshot } }); },
  downloadErrors(previewRef, signal) { return api.download('execution/files/errors', { preview_ref: previewRef }, signal, { types: [APSWorkbenchTransport.types.xlsx] }); },
  async command(kind, action, ref, body) {
    if (kind !== 'execution' || !['create', 'supplement', 'correct', 'report_void', 'import_confirm'].includes(action)) throw failure('现场操作不正确。');
    const path = action === 'create' ? target('tasks', ref) + '/reports' : action === 'import_confirm' ? 'execution/files/confirm' : target('reports', ref) + '/' + (action === 'report_void' ? 'void' : action);
    return api.execute(path, body);
  }
};
export { FieldAPI, initial, readView, list };
export default FieldAPI;
