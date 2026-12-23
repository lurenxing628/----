import C from './MasterOverviewContract.js';
import T from './shared/network/transport.js';
import { readPagedPage } from './shared/session/paged-read.js';
import { ref48, failure } from './shared/contract/kit.js';

const base = '/api/workbench/v1/master-overview';
const query = (scope, token, extra = {}) => ({ scope: JSON.stringify(scope), ...extra, snapshot_ref: token });
async function list(scope, page, token, signal) {
  const { response } = await readPagedPage({
    page,
    snapshotRef: token,
    load: (targetPage, snapshotRef) =>
      T.read(base, query(scope, snapshotRef, { page: targetPage }), { signal, timeout: 20000 }),
  });
  return response;
}
async function detail(scope, selected, section, page, token, signal) {
  return T.read(
    base + '/entities/' + selected.domain + '/' + selected.entity_ref,
    query(scope, token, { section, detail_page: page }),
    { signal, timeout: 20000 },
  );
}
async function locate(scope, selected, token, signal) {
  if (!ref48(selected.entity_ref) || !C.domains.some((row) => row[0] === selected.domain))
    throw failure('定位目标不正确。');
  return T.read(base + '/locate/' + selected.domain + '/' + selected.entity_ref, query(scope, token), {
    signal,
    timeout: 20000,
  });
}
// 文件名与后缀已由 transport.download 校验；这里只核对快照与行数两个业务头。
async function exportFile(scope, token, signal) {
  const file = await T.download(base + '/export', query(scope, token), {
    signal,
    timeout: 20000,
    types: [T.types.csv],
  });
  const countText = file.header('X-Workbench-Row-Count'),
    count = Number(countText);
  if (
    file.header('X-Workbench-Snapshot-Ref') !== token ||
    countText === null ||
    !/^(0|[1-9][0-9]*)$/.test(countText) ||
    !Number.isSafeInteger(count)
  )
    throw failure('导出范围或数据版本对不上，没有开始下载。请刷新后重试。');
  return { blob: file.blob, filename: file.filename, count };
}
const APSMasterOverviewAPI = { list, detail, locate, export: exportFile };

export { APSMasterOverviewAPI, list, detail, locate, exportFile as export };
export default APSMasterOverviewAPI;
