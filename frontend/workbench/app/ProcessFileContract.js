import A from './ProcessActionContract.js';
import { failure, ref48, token32 } from './shared/contract/kit.js';

function hoursCounts(data) {
  return {
    changed: data.summary.new + data.summary.update,
    unchanged: data.summary.unchanged,
    rejected: data.summary.rejected,
  };
}
function confirmInput(data, groupRefs) {
  const groupSet = new Set(groupRefs);
  if (
    groupSet.size !== groupRefs.length ||
    groupRefs.length !== data.affected_groups.length ||
    data.affected_groups.some((group) => !groupSet.has(group.ref))
  )
    throw failure('请逐项核对并勾选全部受影响的外协组，未自动解除任何组。');
  return { preview_ref: data.preview_ref, discard_group_refs: groupRefs };
}
function exportBody(request, selection, format) {
  if (!['all', 'filtered', 'explicit'].includes(selection) || !['csv', 'xlsx'].includes(format))
    throw failure('请先选择导出范围和文件格式。');
  if (request.target_ref) {
    if (
      selection !== 'explicit' ||
      !ref48(request.target_ref) ||
      !token32(request.snapshot_ref) ||
      !Number.isSafeInteger(request.page_size) ||
      request.page_size < 1 ||
      request.page_size > 200
    )
      throw failure('当前详情只导出这条零件，请刷新详情后再试。');
    return {
      format,
      selection,
      scope: {},
      snapshot_ref: request.snapshot_ref,
      page_size: request.page_size,
      target_ref: request.target_ref,
      refs: [request.target_ref],
    };
  }
  return {
    ...A.listContext(request),
    format,
    selection,
    ...(selection === 'explicit' ? { refs: A.selection(request.refs, true) } : {}),
  };
}
// 路线文件导入确收后的成功提示摘要，工艺列表与零件详情共用这唯一口径。
function routeImportNotice(receipt) {
  const summary = receipt.data.summary;
  const parts = [];
  if (summary.new) parts.push('新增 ' + summary.new + ' 条');
  if (summary.update) parts.push('更新 ' + summary.update + ' 条');
  if (summary.unchanged) parts.push('不变 ' + summary.unchanged + ' 条');
  return {
    message: parts.length ? '工艺路线导入已完成：' + parts.join('，') + '。' : '工艺路线已核对完成。',
    issues: receipt.warnings,
  };
}
// 这份导入预检的问题清单（GET ?preview_ref=），与基础资料、批次的问题清单同一形态。
const issuesPath = (kind) => 'process-files/' + kind + '/import-errors';
const APSProcessFiles = { confirmInput, exportBody, hoursCounts, routeImportNotice, issuesPath };

export { APSProcessFiles, confirmInput, exportBody, hoursCounts, routeImportNotice, issuesPath };
export default APSProcessFiles;
