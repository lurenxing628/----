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
const current = { result_source: 'external_maintenance_journal', action: 'restore', state: 'succeeded', restart_required: true,
  database_origin: 'selected_backup', restart_scope: 'restoring_process', references_require_reload: true,
  source_verification: { basis: 'file_signature_and_sqlite', target: 'verified', protection: 'captured', sqlite_integrity: 'passed' } };
assert.deepEqual(clone(R.sourceFacts(current)), [['所选备份文件', '文件信息未变'], ['保护副本文件', '已记录文件信息'], ['数据库完整性检查', '完整性检查通过']]);
const doneOp = { ...current, job_ref: '1'.repeat(32), terminal: true };
assert.equal(R.describe({ state: 'restart_required', job_ref: '1'.repeat(32) }, doneOp, doneOp).uncertain, false);
assert.deepEqual(clone(R.host({
  ok: true, schema_version: 1,
  meta: { source: 'production', result_source: 'external_maintenance_journal' },
  data: { kind: 'restore_host', host: { state: 'ready', operations_available: true } }
})), { state: 'ready', operations_available: true });
assert.equal(R.jobPath('a'.repeat(32)), '/jobs/' + 'a'.repeat(32));
assert.throws(() => R.jobPath('bad'));
const apiCompiled = compile({
  sources: ['shared/contract/kit.js', 'SystemRestoreStatus.js', 'SystemMaintenanceAPI.js'].map(rel => ({
    path: rel,
    code: fs.readFileSync(path.join(__dirname, '../../frontend/workbench/app', rel), 'utf8'),
  })),
  check_combined: false,
});
const apiCtx = vm.createContext({
  Object, Array, String, Number, Boolean, RegExp, JSON, Error,
  __wbStubs: { 'shared/network/transport.js': { envelope: v => v, types: {} } },
});
apiCtx.window = apiCtx;
for (const out of apiCompiled.outputs) vm.runInContext(out.code, apiCtx, { filename: path.join(appDir, out.path) });
const SMA = apiCtx.__wbRuntime.getModule('SystemMaintenanceAPI.js');
for (const kind of ['backup_file', 'restore_event', 'backup_create_event', 'backup_delete_event', 'cleanup_event']) {
  const restored = SMA.pageContext({ tab: 'backups', records: { backups: { page: 1, selection: { key: 'k-' + kind, record_kind: kind } } } });
  assert.deepEqual(clone(restored.records.backups.selection), { key: 'k-' + kind, record_kind: kind });
}
console.log('System file information and SQLite status contracts passed.');
