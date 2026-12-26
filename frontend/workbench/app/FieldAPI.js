import APSResourceAPI from './resource-api.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import { failure, ref48 } from './shared/contract/kit.js';

function initial(value = {}) {
  const scope = { ...(value.scope || {}) };
  delete scope.snapshot_ref;
  return {
    ...scope,
    ...(value.plan_ref ? { plan_ref: value.plan_ref } : {}),
    task_ref: value.task_ref,
    operation_ref: value.operation_ref,
    page: value.table ? value.table.page : undefined,
    size: value.table ? value.table.size : 20,
  };
}
const api = APSResourceAPI.forNamespace('execution');
function target(group, ref) {
  if (!ref48(ref)) throw failure('报工或任务编号无效。');
  return 'execution/' + group + '/' + ref;
}
// 现场范围（含批次列表）、翻页与定位都放在 POST 请求体里读：批次多时查询串会超出请求行长度。
// 带任务定位（task_ref / operation_ref / check_task_ref）时后端按任务找到它现在所在的页，回包的 page.number 就是这一页。
function list(scope, signal) {
  return api.preview('execution/tasks', scope, signal);
}
const FieldAPI = {
  initial,
  list,
  detail(ref, scope, signal) {
    return api.preview(target('tasks', ref), scope, signal);
  },
  previewVoid(ref, input, signal) {
    return api.preview(target('reports', ref) + '/void-preview', { input }, signal);
  },
  // 导入预检只收文件：按文件里的工序永久编号核对当前正式计划，不看页面筛选、所看版本和页面读票。
  previewFile(file, signal) {
    const body = new FormData();
    body.set('file', file);
    return api.preview('execution/files/preview', body, signal);
  },
  download(mode, scope, snapshot, signal, newRowsPerOperation) {
    const body =
      mode === 'template'
        ? { ...scope, snapshot_ref: snapshot, new_rows_per_operation: newRowsPerOperation }
        : { ...scope, snapshot_ref: snapshot };
    return api.download('execution/files/' + mode, {}, signal, {
      types: [APSWorkbenchTransport.types.xlsx],
      body,
    });
  },
  finishEstimate(operationRef, input, requestKey) {
    return api.execute(target('operations', operationRef) + '/finish-estimate', { request_key: requestKey, input });
  },
  registerPause(operationRef, input, requestKey) {
    return api.execute(target('operations', operationRef) + '/pause', { request_key: requestKey, input });
  },
  cancelPause(operationRef, pauseRef, requestKey) {
    return api.execute(target('operations', operationRef) + '/pause/cancel', {
      request_key: requestKey,
      input: { pause_ref: pauseRef },
    });
  },
  async command(kind, action, ref, body) {
    if (kind !== 'execution' || !['create', 'supplement', 'correct', 'report_void', 'import_confirm'].includes(action))
      throw failure('现场操作不正确。');
    const path =
      action === 'create'
        ? target('tasks', ref) + '/reports'
        : action === 'import_confirm'
          ? 'execution/files/confirm'
          : target('reports', ref) + '/' + (action === 'report_void' ? 'void' : action);
    return api.execute(path, body);
  },
};
export { FieldAPI, initial, list };
export default FieldAPI;
