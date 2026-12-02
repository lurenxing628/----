import APSWorkbenchTransport from './shared/network/transport.js';
import { object, checker } from './shared/contract/kit.js';

const source = 'external_maintenance_journal';
const labels = { accepted: '已接收', checking: '检查中', protecting: '生成保护副本', restoring: '恢复中',
  rolling_back: '还原中', succeeded: '已完成', failed: '操作失败', rolled_back: '恢复失败，已还原',
  rollback_failed: '还原失败，需人工核对', recovery_required: '结果不确定，需人工核对' };
const hostLabels = { ready: '系统运行中', draining: '正在准备数据库恢复', restoring: '正在恢复数据库', restart_required: '恢复已结束，请重启软件', recovery_required: '恢复记录需要核对' };
const origins = { selected_backup: '来自所选备份', protection_backup: '已还原到恢复前的保护副本', unchanged: '原数据库未被替换', unconfirmed: '维护记录尚未确认数据库来源' };
const fileStates = { captured: '已记录文件信息', verified: '文件信息未变', not_checked: '尚未核对', unavailable: '文件信息核对资料缺失' };
const sqliteStates = { passed: '完整性检查通过', not_checked: '尚未检查', unavailable: '完整性检查资料缺失' };
const INVALID = '维护状态数据不完整或存在冲突，请重新查询并核对维护记录。';
const check = checker(INVALID);

function envelope(value) {
  check(object(value) && value.ok === true && value.schema_version === 1 && object(value.data) && object(value.meta)
    && value.meta.source === 'production' && value.meta.result_source === source);
  return value.data;
}
function host(value) { const data = envelope(value); check(data.kind === 'restore_host' && object(data.host)); return data.host; }
function sourceFacts(op) {
  const value = op.source_verification;
  return [['所选备份文件', fileStates[value.target]], ['保护副本文件', fileStates[value.protection]], ['数据库完整性检查', sqliteStates[value.sqlite_integrity]]];
}
function jobPath(jobRef) {
  check(typeof jobRef === 'string' && /^[a-f0-9]{32}$/.test(jobRef), '请输入 32 位十六进制维护记录编号。');
  return '/jobs/' + jobRef;
}
function describe(host, op, activeOp) {
  const stopped = !host || host.state !== 'ready';
  const hostOp = stopped && host && host.job_ref ? activeOp : op;
  const uncertain = Boolean(!hostOp || !hostOp.terminal || !host || host.state === 'recovery_required'
    || (stopped && host.job_ref && hostOp.job_ref !== host.job_ref));
  return {
    title: !host ? '无法读取维护状态' : !stopped ? op && op.terminal ? '维护结果已确认' : '系统运行中' : uncertain ? '系统已暂停，维护结果待确认' : '维护已结束，请重启整个软件',
    state: op ? labels[op.state] : '尚未读到维护结果',
    origin: op ? origins[op.database_origin] : origins.unconfirmed,
    guidance: !host ? '无法读取维护状态，请点「重新查询状态」。'
      : !stopped ? op && op.terminal ? '维护已完成，请刷新页面后继续使用。' : '当前系统运行中，可返回工作台继续使用。'
      : uncertain ? '恢复结果待核对，请保留维护编号和备份，联系维护人员；勿重复恢复。'
        : '请关闭整个 APS 软件后重新启动。',
    uncertain
  };
}
const DIAGNOSTIC_FILENAME = '维护诊断.json';
function download(host, result, error) {
  const payload = { scope: 'read_only_maintenance', result_source: source, host, result,
    query_error: error ? error.message : null, database_checked_by_page: false,
    note: '导出当前维护状态。' };
  APSWorkbenchTransport.downloadJSON(DIAGNOSTIC_FILENAME, payload);
}
const SystemRestoreStatus = { envelope, host, sourceFacts, jobPath, describe, download, labels, hostLabels, DIAGNOSTIC_FILENAME };

export {
  SystemRestoreStatus,
  envelope,
  host,
  sourceFacts,
  jobPath,
  describe,
  download,
  labels,
  hostLabels,
  DIAGNOSTIC_FILENAME
};
export default SystemRestoreStatus;
