'use strict';
const assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');
const window = {}, clone = value => JSON.parse(JSON.stringify(value));
const appDir = path.join(__dirname, '../../frontend/workbench/app');
const statusPath = path.join(appDir, 'SystemRestoreStatus.js');
const statusCode = compile({
  sources: [{ path: 'SystemRestoreStatus.js', code: fs.readFileSync(statusPath, 'utf8') }],
  check_combined: false,
}).outputs[0].code;
const R = vm.runInNewContext(statusCode, { window }, { filename: statusPath }).default;
assert.equal('actionOrigin' in R, false, 'SystemRestoreStatus must not keep parallel actionOrigin builder');
assert.equal('sourceFacts' in R, false, 'SystemRestoreStatus must not keep parallel sourceFacts builder');
assert.equal('actionLabels' in R, false, 'SystemRestoreStatus must not keep unused actionLabels');
const current = {
  result_source: 'external_maintenance_journal', action: 'restore', state: 'succeeded', state_label: '已完成',
  restart_required: true, database_origin: 'selected_backup', action_origin: '来自所选备份',
  restart_scope: 'restoring_process', references_require_reload: true,
  source_verification: { basis: 'file_signature_and_sqlite', target: 'verified', protection: 'captured', sqlite_integrity: 'passed' },
  source_facts: [
    { label: '所选备份文件', value: '文件信息未变' },
    { label: '保护副本文件', value: '已记录文件信息' },
    { label: '数据库完整性检查', value: '完整性检查通过' },
  ],
};
const doneOp = { ...current, job_ref: '1'.repeat(32), terminal: true };
const described = R.describe({ state: 'restart_required', job_ref: '1'.repeat(32) }, doneOp, doneOp);
assert.equal(described.uncertain, false);
assert.equal(described.origin, '来自所选备份');
assert.equal(described.state, '已完成');
// labels 导出继续保留供筛选下拉复用。
assert.equal(R.labels.succeeded, '已完成');
// A14: 恢复 POST 发送在途期间，即使提交前实测 host.state 仍为 ready，describe 也必须锁定为提交中，绝不显示“系统运行中”。
const inFlightDesc = R.describe(
  { state: 'ready', job_ref: null },
  null,
  null,
  { action: 'restore', jobRef: '3'.repeat(32), filename: 'bk.db' }
);
assert.equal(inFlightDesc.title, '正在提交恢复请求');
assert.equal(inFlightDesc.uncertain, true);
assert.equal(inFlightDesc.guidance.includes('可返回工作台'), false);
assert.deepEqual(clone(R.host({
  ok: true, schema_version: 1,
  meta: { source: 'production', result_source: 'external_maintenance_journal' },
  data: { kind: 'restore_host', host: { state: 'ready', operations_available: true } }
})), { state: 'ready', operations_available: true });
assert.equal(R.jobPath('a'.repeat(32)), '/jobs/' + 'a'.repeat(32));
assert.throws(() => R.jobPath('bad'));
const downloaded = [];
const apiCompiled = compile({
  sources: ['shared/contract/kit.js', 'SystemRestoreStatus.js', 'SystemMaintenanceAPI.js'].map(rel => ({
    path: rel,
    code: fs.readFileSync(path.join(__dirname, '../../frontend/workbench/app', rel), 'utf8'),
  })),
  check_combined: false,
});
let nextLookupPayload = null;
const apiCtx = vm.createContext({
  Object, Array, String, Number, Boolean, RegExp, JSON, Error,
  __wbStubs: {
    'shared/network/transport.js': {
      envelope: v => v,
      types: {},
      read: async () => nextLookupPayload,
      downloadJSON: (name, payload) => downloaded.push({ name, payload }),
    },
  },
});
apiCtx.window = apiCtx;
for (const out of apiCompiled.outputs) vm.runInContext(out.code, apiCtx, { filename: path.join(appDir, out.path) });
const SMA = apiCtx.__wbRuntime.getModule('SystemMaintenanceAPI.js');
const SRS = apiCtx.__wbRuntime.getModule('SystemRestoreStatus.js').default;
SRS.download(
  { state: 'recovery_required', job_ref: '1'.repeat(32) },
  { kind: 'file_operation', operation: doneOp },
  {
    reference: '2'.repeat(32),
    activeResult: { kind: 'file_operation', operation: doneOp },
    inFlight: null,
    queryError: new Error('历史查询失败'),
    activeError: new Error('活动单读取失败'),
    commandError: new Error('命令连接中断'),
  }
);
assert.deepEqual(clone(downloaded[0].payload.query), { reference: '2'.repeat(32) });
assert.equal(downloaded[0].payload.active_result.operation.job_ref, '1'.repeat(32));
assert.equal(downloaded[0].payload.in_flight, null);
assert.equal(downloaded[0].payload.query_error, '历史查询失败');
assert.equal(downloaded[0].payload.active_error, '活动单读取失败');
assert.equal(downloaded[0].payload.command_error, '命令连接中断');
for (const kind of ['backup_file', 'restore_event', 'backup_create_event', 'backup_delete_event', 'cleanup_event']) {
  const restored = SMA.pageContext({ tab: 'backups', records: { backups: { page: 1, selection: { key: 'k-' + kind, record_kind: kind } } } });
  assert.deepEqual(clone(restored.records.backups.selection), { key: 'k-' + kind, record_kind: kind });
}
(async () => {
  nextLookupPayload = {
    ok: true, schema_version: 1,
    meta: { source: 'production', result_source: 'external_maintenance_journal' },
    data: { kind: 'file_operation', operation: { ...doneOp, state_label: '' } },
  };
  await assert.rejects(() => SMA.lookupJob('1'.repeat(32)), /维护数据不完整/);
  nextLookupPayload = {
    ok: true, schema_version: 1,
    meta: { source: 'production', result_source: 'external_maintenance_journal' },
    data: { kind: 'file_operation', operation: doneOp },
  };
  assert.equal((await SMA.lookupJob('1'.repeat(32))).operation.state_label, '已完成');
  console.log('System file information and SQLite status contracts passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
