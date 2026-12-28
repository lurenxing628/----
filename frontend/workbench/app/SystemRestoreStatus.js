import APSWorkbenchTransport from './shared/network/transport.js';
import { object, checker } from './shared/contract/kit.js';

const source = 'external_maintenance_journal';
const labels = {
  accepted: '已接收',
  checking: '检查中',
  protecting: '生成保护副本',
  restoring: '恢复中',
  rolling_back: '还原中',
  succeeded: '已完成',
  failed: '操作失败',
  rolled_back: '恢复失败，已还原',
  rollback_failed: '还原失败，需人工核对',
  recovery_required: '结果不确定，需人工核对',
};
const hostLabels = {
  ready: '系统运行中',
  draining: '正在准备数据库恢复',
  restoring: '正在恢复数据库',
  restart_required: '恢复已结束，请重启软件',
  recovery_required: '上次恢复结果需要核对',
};
const UNCONFIRMED_ORIGIN = '维护记录尚未确认数据库来源';
const INVALID = '维护状态数据不完整或存在冲突，请重新查询并核对维护记录。';
const check = checker(INVALID);

function envelope(value) {
  check(
    object(value) &&
      value.ok === true &&
      object(value.data) &&
      object(value.meta) &&
      value.meta.result_source === source,
  );
  return value.data;
}
function host(value) {
  const data = envelope(value);
  check(data.kind === 'restore_host' && object(data.host));
  return data.host;
}
function jobPath(jobRef) {
  check(typeof jobRef === 'string' && /^[a-f0-9]{32}$/.test(jobRef), '请输入 32 位十六进制维护记录编号。');
  return '/jobs/' + jobRef;
}
function describe(host, op, activeOp, inFlight) {
  if (inFlight) {
    return {
      title: '正在提交恢复操作',
      state: op ? op.state_label : '正在提交恢复操作',
      origin: op ? op.action_origin : UNCONFIRMED_ORIGIN,
      guidance: '恢复操作正在提交，请稍候；请保留本次维护编号，勿关闭页面或重复恢复。',
      uncertain: true,
    };
  }
  const stopped = !host || host.state !== 'ready';
  const hostOp = stopped && host && host.job_ref ? activeOp : op;
  const uncertain = Boolean(
    !hostOp ||
      !hostOp.terminal ||
      !host ||
      host.state === 'recovery_required' ||
      (stopped && host.job_ref && hostOp.job_ref !== host.job_ref),
  );
  return {
    title: !host
      ? '无法读取维护状态'
      : !stopped
        ? op && op.terminal
          ? '维护结果已确认'
          : '系统运行中'
        : uncertain
          ? '系统已暂停，维护结果待确认'
          : '维护已结束，请重启整个软件',
    state: op ? op.state_label : '尚未读到维护结果',
    origin: op ? op.action_origin : UNCONFIRMED_ORIGIN,
    guidance: !host
      ? '无法读取维护状态，请点「重新查询状态」。'
      : !stopped
        ? op && op.terminal
          ? '维护已完成，请刷新页面后继续使用。'
          : '当前系统运行中，可返回工作台继续使用。'
        : uncertain
          ? '恢复结果待核对，请保留维护编号和备份，联系维护人员；勿重复恢复。'
          : host && host.state === 'restart_required' && host.restart_supported === true
            ? '请点击下方「立即重启服务并重新进入」完成重启；也可关闭整个 APS 软件后重新启动。'
            : '请关闭整个 APS 软件后重新启动。',
    uncertain,
  };
}
const DIAGNOSTIC_FILENAME = '维护诊断.json';
function download(host, result, { reference, activeResult, inFlight, queryError, activeError, commandError }) {
  const op = result && result.kind === 'file_operation' ? result.operation : null;
  const payload = {
    scope: 'read_only_maintenance',
    result_source: source,
    host,
    in_flight: inFlight ? { action: inFlight.action, job_ref: inFlight.jobRef, filename: inFlight.filename } : null,
    active_result: activeResult,
    result,
    query: { reference },
    query_error: queryError ? queryError.message : null,
    active_error: activeError ? activeError.message : null,
    command_error: commandError ? commandError.message : null,
    database_checked_by_page: false,
    action_origin: op ? op.action_origin : UNCONFIRMED_ORIGIN,
    source_facts: op ? op.source_facts : [],
    note: '导出当前维护状态。',
  };
  APSWorkbenchTransport.downloadJSON(DIAGNOSTIC_FILENAME, payload);
}
const SystemRestoreStatus = { envelope, host, jobPath, describe, download, labels, hostLabels, DIAGNOSTIC_FILENAME };

export { SystemRestoreStatus, envelope, host, jobPath, describe, download, labels, hostLabels, DIAGNOSTIC_FILENAME };
export default SystemRestoreStatus;
