import C from './MasterOverviewContract.js';
import T from './shared/network/transport.js';
import { ref48, failure } from './shared/contract/kit.js';

const base = '/api/workbench/v1/master-overview';
const query = (scope, extra = {}) => ({ scope: JSON.stringify(scope), ...extra });
async function list(scope, page, signal) {
  return T.read(base, query(scope, { page }), { signal, timeout: 20000 });
}
async function detail(scope, selected, section, page, signal) {
  return T.read(
    base + '/entities/' + selected.domain + '/' + selected.entity_ref,
    query(scope, { section, detail_page: page }),
    { signal, timeout: 20000 },
  );
}
async function locate(scope, selected, signal) {
  if (!ref48(selected.entity_ref) || !C.domains.some((row) => row[0] === selected.domain))
    throw failure('定位目标不正确。');
  return T.read(base + '/locate/' + selected.domain + '/' + selected.entity_ref, query(scope), {
    signal,
    timeout: 20000,
  });
}
// 文件名与后缀已由 transport.download 校验；这里核对数据截至时间与行数两个业务头。
async function exportFile(scope, asOf, sourceStamp, signal) {
  const file = await T.download(base + '/export', query(scope, { as_of: asOf, source_stamp: sourceStamp }), {
    signal,
    timeout: 20000,
    types: [T.types.csv],
  });
  const countText = file.header('X-Workbench-Row-Count'),
    count = Number(countText);
  if (
    file.header('X-Workbench-As-Of') !== asOf ||
    countText === null ||
    !/^(0|[1-9][0-9]*)$/.test(countText) ||
    !Number.isSafeInteger(count)
  )
    throw failure('数据已更新，请刷新后重新导出。');
  return { blob: file.blob, filename: file.filename, count };
}
const APSMasterOverviewAPI = { list, detail, locate, export: exportFile };

export { APSMasterOverviewAPI, list, detail, locate, exportFile as export };
export default APSMasterOverviewAPI;
