import T from './shared/network/transport.js';
import { useQuery } from './shared/session/query.js';
import { readPagedPage } from './shared/session/paged-read.js';
import APSResourceContract from './resource-contract.js';
import { object, ref48, failure, commandReceipt } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
// 本文件另外保证（基础资料族）：列表页落在有效页码上（无票跨页或越过末页时先定版本再读目标页），命令结果已到终态。
const prefix = '/api/workbench/v1/';
const kinds = new Set(['material', 'op_type', 'machine', 'operator', 'supplier', 'machine_group', 'shift_profile']);
const fileKinds = new Set(['material', 'op_type', 'machine', 'operator', 'supplier']);
// 只有增量导入和导出、没有批量删除的文件家族：关联资料与日历，各自的确认路径挂在哪个文件入口下。
const importOnlyBase = {
  operator_machine: 'relation-files',
  work_calendar: 'calendar-files',
  operator_calendar: 'calendar-files',
};
const importOnlyKinds = new Set(Object.keys(importOnlyBase));
// 个人日历的三个写入动作（单日保存、单日清除、按范围设置或清除）；意图里保持 kind=operator，保存后的刷新逻辑才认得出该读哪一页。
const calendarActions = new Map([
  ['calendar_upsert', 'upsert'],
  ['calendar_delete', 'delete'],
  ['calendar_range', 'range-confirm'],
]);
// 资源家族的文件只有 CSV 与 XLSX 两种。
const fileTypes = [T.types.csv, T.types.xlsx];
// 资源家族沿用相对路径；拼成工作台绝对路径后再交给 transport。
const absolute = (path) => (path.startsWith('/') ? path : prefix + path);
function resource(kind, ref) {
  if (!kinds.has(kind)) throw failure('不支持这类基础资料。');
  if (ref != null && !ref48(ref)) throw failure('这条记录已失效，请重新选择。');
  return 'entities/' + kind + (ref == null ? '' : '/' + ref);
}
function tableScope(scope) {
  if (!object(scope)) throw failure('列表范围不完整，请刷新后重试。');
  const result = { ...scope };
  ['status', 'category', 'snapshot_ref'].forEach((key) => {
    if (result[key] === '' || result[key] === null || result[key] === undefined) delete result[key];
  });
  if (Object.prototype.hasOwnProperty.call(result, 'column_filters')) {
    if (!object(result.column_filters)) throw failure('列筛选范围不完整，请刷新列表后重新筛选。');
    if (!Object.keys(result.column_filters).length) delete result.column_filters;
  }
  return result;
}
// 各命名空间的写入路径：日历只有日历动作；文件入口只确认本次预检；其余是基础资料的增改删与人员、设备的附属动作。
// 工艺、批次、现场的写入路径由各自的领域 API 拼，不走这里。
function commandPath(namespace, kind, action, ref) {
  if (namespace === 'calendar') {
    if (kind !== 'calendar' || !['upsert', 'delete', 'confirm', 'defaults'].includes(action))
      throw failure('工作日历操作不正确。');
    return 'calendar/' + (action === 'confirm' ? 'range/confirm' : action);
  }
  const files = /^(.+)_files$/.exec(namespace);
  if (files) {
    const family = files[1],
      importOnly = importOnlyKinds.has(family);
    if (
      !(importOnly ? [family + '_import'] : [family + '_import', family + '_bulk']).includes(kind) ||
      action !== 'confirm'
    )
      throw failure('确认操作与当前预检结果不一致。');
    return importOnly
      ? importOnlyBase[family] + '/' + family + '/confirm'
      : kind === family + '_import'
        ? 'imports/' + family + '/confirm'
        : 'entities/' + family + '/bulk-confirm';
  }
  if (kind === 'machine' && ['downtime_create', 'downtime_update', 'downtime_cancel'].includes(action) && ref !== null)
    return resource(kind, ref) + '/downtimes/' + action.slice(9);
  if (kind === 'machine' && action === 'operator_permissions' && ref !== null)
    return resource(kind, ref) + '/operator-permissions/confirm';
  if (kind === 'operator' && action === 'machine_permissions' && ref !== null)
    return resource(kind, ref) + '/machine-permissions/confirm';
  if (kind === 'operator' && calendarActions.has(action) && ref !== null)
    return resource(kind, ref) + '/calendar/' + calendarActions.get(action);
  if (!['create', 'update', 'delete'].includes(action) || (action === 'create') !== (ref === null))
    throw failure('保存操作与所选记录不一致。');
  return resource(kind, ref) + '/' + action;
}
function create(namespace) {
  if (
    !['resources', 'calendar', 'catalog', 'process', 'batches', 'execution'].includes(namespace) &&
    ![...fileKinds, ...importOnlyKinds].some((kind) => namespace === kind + '_files')
  )
    throw failure('基础资料操作入口不正确。');
  const api = {
    query(path, scope, signal) {
      return T.read(absolute(path), scope, { signal, timeout: 20000 });
    },
    preview(path, body, signal) {
      return T.preview(absolute(path), body, { signal, timeout: 20000 });
    },
    async execute(path, body) {
      return commandReceipt(await T.command(absolute(path), body, { timeout: 20000 }), ['committed', 'unchanged']);
    },
    list(kind, scope, signal) {
      const normalized = tableScope(scope);
      return normalized.column_filters
        ? api.preview(resource(kind) + '/query', normalized, signal)
        : api.query(resource(kind), normalized, signal);
    },
    // 列表页：无快照票直接请求第 2+ 页（刷新、外部写入或恢复旧页码）时经统一分页首读原语按服务端 page.pages 夹断后再读目标页。
    async listPage(kind, scope, signal) {
      const { response } = await readPagedPage({
        page: scope.page,
        snapshotRef: scope.snapshot_ref,
        load: (targetPage, snapshotRef) =>
          api.list(kind, { ...scope, page: targetPage, snapshot_ref: snapshotRef }, signal),
      });
      return response;
    },
    facets(kind, request, signal) {
      return api.preview(resource(kind) + '/facets', { ...request, scope: tableScope(request.scope) }, signal);
    },
    facetSelection(kind, request, signal) {
      return api.preview(resource(kind) + '/facet-selection', { ...request, scope: tableScope(request.scope) }, signal);
    },
    detail(kind, ref, signal) {
      return api.query(resource(kind, ref), {}, signal);
    },
    relations(ref, scope, signal) {
      return api.query(resource('op_type', ref) + '/relations', scope, signal);
    },
    summary(signal) {
      return api.query('resources/summary', {}, signal);
    },
    calendarDefaults(signal) {
      return api.query('calendar/defaults', {}, signal);
    },
    async machinePermissionChoices(ref, signal) {
      return (await api.query(resource('operator', ref) + '/machine-permissions/choices', {}, signal)).data;
    },
    async machinePermissionsPreview(ref, body, signal) {
      return (await api.preview(resource('operator', ref) + '/machine-permissions/preview', body, signal)).data;
    },
    operatorPermissions(ref, signal) {
      return api.query(resource('machine', ref) + '/operator-permissions', {}, signal);
    },
    async operatorPermissionsPreview(ref, body, signal) {
      return (await api.preview(resource('machine', ref) + '/operator-permissions/preview', body, signal)).data;
    },
    downtimes(ref, signal) {
      return api.query(resource('machine', ref) + '/downtimes', {}, signal);
    },
    command(kind, action, ref, body) {
      return api.execute(commandPath(namespace, kind, action, ref), body);
    },
    download(path, scope, signal, options = {}) {
      return T.download(absolute(path), scope, { types: fileTypes, timeout: 20000, ...options, signal });
    },
  };
  return api;
}
const instances = new Map();
function forNamespace(namespace) {
  let api = instances.get(namespace);
  if (!api) instances.set(namespace, (api = create(namespace)));
  return api;
}
function useCounts(revision) {
  const read = useQuery((signal) => forNamespace('resources').summary(signal), [revision]),
    data = read.result && read.result.data;
  const names = { process: 'part', op_int: 'internal_op_types', op_ext: 'external_op_types' };
  // counts.summary 就是汇总读取本身（结果、加载、失败、重读）；读取失败只有一份，在 counts.summary.error；各节点只带自己的数量。
  const counts = Object.fromEntries(
    Object.keys(APSResourceContract.nodes)
      .filter((node) => node !== 'calendar')
      .map((node) => [node, { total: data ? data.counts[names[node] || node] : null }]),
  );
  counts.summary = read;
  return counts;
}
const APSResourceAPI = { forNamespace, useCounts };
export { APSResourceAPI, forNamespace, useCounts };
export default APSResourceAPI;
