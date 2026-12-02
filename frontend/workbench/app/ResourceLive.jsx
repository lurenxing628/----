import React from './shared/runtime/react.js';
import APSCalendarFile from './CalendarFileContract.js';
import APSRelationFile from './RelationFileContract.js';
import ResourceWorkspace from './ResourceWorkspace.jsx';
import { ErrorBox } from './ResourceControls.jsx';
import ProcessWorkspace from './ProcessWorkspace.jsx';
import ResourceCalendar from './ResourceCalendar.jsx';
import ResourceCatalog from './ResourceCatalog.jsx';
import CalendarFileActions from './CalendarFileActions.jsx';
import RelationFileActions from './RelationFileActions.jsx';
import ResourceMaterialActions from './ResourceMaterialActions.jsx';
import ResourceFileActions from './ResourceFileActions.jsx';
import { failure } from './shared/contract/kit.js';

const fileKinds = ['material', 'op_type', 'machine', 'operator', 'supplier'];
// 附属资料按它挂靠的那类基础资料开入口：在人员页维护可操作设备和个人日历。
const attachedTo = { operator: ['operator_machine', 'operator_calendar'] };
const importOnlyKinds = ['operator_machine', 'operator_calendar', 'work_calendar'];
// 走日历文件对话框的家族：它们的导出范围是日期区间，不是列表的三档筛选。
const calendarFileKinds = ['work_calendar', 'operator_calendar'];
function familyLabel(family) {
  return calendarFileKinds.includes(family) ? APSCalendarFile.labels[family] : APSRelationFile.labels[family];
}
// 宿主给资源页的入口：按钮说要打开哪种维护向导，宿主挂出对应的对话框；回执与关闭再经 committed / close 交回发起方。
function hostEntries(open) {
  const openAttached = (mode, kind, request) => {
    // 一类基础资料可以挂多种附属资料，所以要打开哪一种由按钮自己说，主机不替它猜。
    if (!(attachedTo[kind] || []).includes(request && request.family))
      throw failure('这类基础资料没有这种可以用文件维护的附属资料。');
    return open(mode, request.family, request);
  };
  return {
    supports: (name, kind) => ['openRelationImport', 'openRelationExport'].includes(name) ? !!(attachedTo[kind] || []).length
      : ['openImport', 'openExport', 'openBulk'].includes(name) && fileKinds.includes(kind),
    attachedFiles: kind => (attachedTo[kind] || []).map(family => ({ family, label: familyLabel(family) })),
    openImport: (kind, request) => open('import', kind, request),
    openExport: (kind, request) => open('export', kind, request),
    openBulk: (kind, request) => open('bulk', kind, request),
    openCatalog: (kind, request) => open('catalog', kind, request),
    openRelationImport: (kind, request) => openAttached('import', kind, request),
    openRelationExport: (kind, request) => openAttached('export', kind, request),
    openCalendarFile(mode, request) {
      if (!['import', 'export'].includes(mode)) throw failure('日历文件只支持导入和导出。');
      return open(mode, 'work_calendar', request);
    }
  };
}
function ResourceLive({ onNavigate, initialContext }) {
  const [auxiliary, setAuxiliary] = React.useState(null), [revision, setRevision] = React.useState(0);
  const host = React.useMemo(() => hostEntries((type, kind, request) => { setAuxiliary({ type, kind, request }); }), []);
  const [target] = React.useState(() => ResourceWorkspace.navigation(initialContext));
  // 三种入口各有一种回执接法：目录维护由资源表单打开，回执推进宿主版本让背景列表与汇总重读（设备组、班次名称显示在列表里），
  // 回执和关闭都交回表单；全局日历文件由日历页打开，回执只推进宿主版本让日历与汇总重读；其余资源文件由资源页打开，回执交回资源页，关闭不用通知。
  function committed(...args) {
    if (auxiliary.type === 'catalog') { setAuxiliary(null); setRevision(value => value + 1); auxiliary.request.onCommitted(...args); }
    else if (auxiliary.kind === 'work_calendar') setRevision(value => value + 1);
    else auxiliary.request.onCommitted(...args);
  }
  function close() {
    setAuxiliary(null);
    if (auxiliary.type === 'catalog') auxiliary.request.onClosed();
  }
  return <>
    <ErrorBox error={target.error} />
    <ResourceWorkspace host={host} onNavigate={onNavigate} externalRevision={revision}
      rememberEnabled={!auxiliary && !target.error}
      admittedTarget={target.error ? { context: null } : target}
      renderPart={({ onRefresh, admittedContext, rememberEnabled }) => <ProcessWorkspace onCommitted={onRefresh} admittedContext={admittedContext} rememberEnabled={rememberEnabled} />}
      renderCalendar={({ onCommitted, externalRevision, admittedContext, rememberEnabled, summaryState }) => <ResourceCalendar onCommitted={onCommitted} externalRevision={externalRevision} admittedContext={admittedContext} rememberEnabled={rememberEnabled} summaryState={summaryState}
        onOpenFile={(mode, context) => host.openCalendarFile(mode, { refs: [], scope: {}, ...context })} />} />
    {auxiliary && (auxiliary.type === 'catalog' ? <ResourceCatalog kind={auxiliary.kind} onClose={close} onCommitted={committed} /> :
      calendarFileKinds.includes(auxiliary.kind) ? <CalendarFileActions kind={auxiliary.kind} month={auxiliary.request.month} mode={auxiliary.type} request={auxiliary.request} onClose={close} onCommitted={committed} /> :
        importOnlyKinds.includes(auxiliary.kind) ? <RelationFileActions kind={auxiliary.kind} mode={auxiliary.type} request={auxiliary.request} onClose={close} onCommitted={committed} /> :
        auxiliary.kind === 'material' ? <ResourceMaterialActions mode={auxiliary.type} request={auxiliary.request} onClose={close} onCommitted={committed} /> :
          <ResourceFileActions kind={auxiliary.kind} mode={auxiliary.type} request={auxiliary.request} onClose={close} onCommitted={committed} />)}
  </>;
}

export { ResourceLive };
export default ResourceLive;
