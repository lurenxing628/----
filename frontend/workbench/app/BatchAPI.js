import APSWorkbenchTransport from './shared/network/transport.js';
import APSResourceAPI from './resource-api.js';
import C from './BatchContract.js';
import { readPagedPage } from './shared/session/paged-read.js';
import { failure, ref48 } from './shared/contract/kit.js';

const root = 'entities/batch',
  xlsx = { types: [APSWorkbenchTransport.types.xlsx] };
const api = APSResourceAPI.forNamespace('batches');
const entity = (ref) => {
  if (!ref48(ref)) throw failure('这个批次已失效，请返回批次列表重新选择。');
  return root + '/' + ref;
};
const APSBatchAPI = {
  list(scope = {}, signal) {
    return api.preview(root + '/query', scope, signal);
  },
  async listPage(scope, signal) {
    const { response } = await readPagedPage({
      page: scope.page,
      snapshotRef: scope.snapshot_ref,
      load: (targetPage, snapshotRef) =>
        APSBatchAPI.list({ ...scope, page: targetPage, snapshot_ref: snapshotRef }, signal),
    });
    return response;
  },
  detail(ref, signal) {
    return api.query(entity(ref), {}, signal);
  },
  operationChoices(batchRef, operationRef, signal) {
    return api.query(root + '/choices', { batch_ref: batchRef, operation_ref: operationRef }, signal);
  },
  choices(signal) {
    return api.query(root + '/choices', {}, signal);
  },
  materialChoices(scope, signal) {
    return api.query('entities/material', { ...scope, status: 'active', size: 20 }, signal);
  },
  materialDetail(ref, signal) {
    return api.query('entities/material/' + ref, {}, signal);
  },
  facets(scope, field, signal) {
    return api.preview(root + '/facets', { scope, field }, signal);
  },
  selection(scope, signal) {
    return api.preview(root + '/selection', scope, signal);
  },
  importPreview(file, mode, scope, snapshot, signal) {
    const body = new FormData();
    body.set('file', file);
    body.set('mode', mode);
    body.set('scope', JSON.stringify(scope));
    body.set('snapshot_ref', snapshot);
    return api.preview(root + '/import-preview', body, signal);
  },
  exportPreview(selection, scope, refs, signal) {
    return api.preview(
      root + '/export-preview',
      { selection, scope, ...(selection === 'selected' ? { refs } : {}) },
      signal,
    );
  },
  downloadTemplate(signal) {
    return api.download(root + '/template', {}, signal, xlsx);
  },
  downloadExport(exportRef, signal) {
    return api.download(root + '/export', { export_ref: exportRef }, signal, xlsx);
  },
  pin(ref, pinned, requestKey) {
    return api.execute(entity(ref) + '/pin', { request_key: requestKey, input: { pinned: Boolean(pinned) } });
  },
  pinActions(batchRefs, signal) {
    if (!Array.isArray(batchRefs) || batchRefs.length > 100 || !batchRefs.every(ref48)) {
      throw failure('批次编号无效，请刷新页面后重试。');
    }
    return api.preview(root + '/pin-actions', { batch_refs: batchRefs }, signal);
  },
  preview(action, ref, input, scope, snapshot, signal) {
    if (action === 'bulk') return api.preview(root + '/bulk-preview', { input, scope, snapshot_ref: snapshot }, signal);
    if (['sync', 'split', 'unsplit'].includes(action))
      return api.preview(entity(ref) + '/' + action + '-preview', { input, snapshot_ref: snapshot }, signal);
    throw failure('批次预检操作不正确。');
  },
  async command(kind, action, ref, body) {
    if (kind !== 'batch' || !C.actions.includes(action)) throw failure('批次操作不正确。');
    let path;
    if (action === 'create') {
      if (ref !== null) throw failure('新增批次不能绑定已有批次。');
      path = root + '/create';
    } else if (['bulk_confirm', 'import_confirm'].includes(action)) {
      path = root + (action === 'bulk_confirm' ? '/bulk-confirm' : '/import-confirm');
    } else path = entity(ref) + '/' + (action.endsWith('_confirm') ? action.replace('_', '-') : action);
    return api.execute(path, body);
  },
};

export { APSBatchAPI };
export default APSBatchAPI;
