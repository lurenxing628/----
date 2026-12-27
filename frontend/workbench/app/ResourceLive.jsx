import React from './shared/runtime/react.js';
import APSCalendarFile from './CalendarFileContract.js';
import APSRelationFile from './RelationFileContract.js';
import ResourceWorkspace from './ResourceWorkspace.jsx';
import { Button, ErrorBox } from './ResourceControls.jsx';
import ProcessWorkspace from './ProcessWorkspace.jsx';
import ResourceCalendar from './ResourceCalendar.jsx';
import ResourceCatalog from './ResourceCatalog.jsx';
import CalendarFileActions from './CalendarFileActions.jsx';
import RelationFileActions from './RelationFileActions.jsx';
import ResourceMaterialActions from './ResourceMaterialActions.jsx';
import ResourceFileActions from './ResourceFileActions.jsx';
import { useWriteSettlement } from './shared/session/write-settlement.js';
import { failure } from './shared/contract/kit.js';

const fileKinds = ['material', 'op_type', 'machine', 'operator', 'supplier'];
// 附属资料按它挂靠的那类基础资料开入口：在人员页维护可操作设备和个人日历。
const attachedTo = { operator: ['operator_machine', 'operator_calendar'] };
// 走日历文件对话框的家族：它们的导出范围是日期区间，不是列表的三档筛选。
const calendarFileKinds = ['work_calendar', 'operator_calendar'];
function familyLabel(family) {
  return calendarFileKinds.includes(family) ? APSCalendarFile.labels[family] : APSRelationFile.labels[family];
}
// 宿主给资源页的入口：按钮说要打开哪种维护向导，宿主挂出对应的对话框；回执与关闭再经 committed / close 交回发起方。
// 打开导入窗的页面在 request.reload 里给出重读本页的入口（返回 Promise，读到才算刷新完）。
function hostEntries(open) {
  const openAttached = (mode, kind, request) => {
    // 一类基础资料可以挂多种附属资料，所以要打开哪一种由按钮自己说，主机不替它猜。
    if (!(attachedTo[kind] || []).includes(request && request.family))
      throw failure('这类基础资料没有这种可以用文件维护的附属资料。');
    return open(mode, request.family, request);
  };
  return {
    supports: (name, kind) =>
      ['openRelationImport', 'openRelationExport'].includes(name)
        ? !!(attachedTo[kind] || []).length
        : ['openImport', 'openExport', 'openBulk'].includes(name) && fileKinds.includes(kind),
    attachedFiles: (kind) => (attachedTo[kind] || []).map((family) => ({ family, label: familyLabel(family) })),
    openImport: (kind, request) => open('import', kind, request),
    openExport: (kind, request) => open('export', kind, request),
    openBulk: (kind, request) => open('bulk', kind, request),
    openCatalog: (kind, request = {}) => open('catalog', kind, request),
    openRelationImport: (kind, request) => openAttached('import', kind, request),
    openRelationExport: (kind, request) => openAttached('export', kind, request),
    openCalendarFile(mode, request) {
      if (!['import', 'export'].includes(mode)) throw failure('日历文件只支持导入和导出。');
      return open(mode, 'work_calendar', request);
    },
  };
}
const returnLabels = {
  run: '返回排产检查',
  basedata: '返回资料总览',
  dashboard: '返回值班台',
  batches: '返回批次列表',
};
function calendarImportNotice(receipt) {
  const { summary } = receipt.data;
  const parts = [];
  if (summary.new) parts.push('新增 ' + summary.new + ' 条');
  if (summary.update) parts.push('更新 ' + summary.update + ' 条');
  if (summary.unchanged) parts.push('不变 ' + summary.unchanged + ' 条');
  return {
    message: parts.length ? '工作日历导入已完成：' + parts.join('，') + '。' : '工作日历导入结果已确认。',
    issues: receipt.warnings,
  };
}
function ResourceLive({ onNavigate, initialContext }) {
  const [auxiliary, setAuxiliary] = React.useState(null),
    [revision, setRevision] = React.useState(0);
  const host = React.useMemo(
    () =>
      hostEntries((type, kind, request) => {
        setAuxiliary({ type, kind, request });
      }),
    [],
  );
  const [target] = React.useState(() => ResourceWorkspace.navigation(initialContext));
  const back = initialContext && initialContext.return_to;
  // 单所有者一次结算：目录维护关窗并推进宿主版本；导入确收后记下回执、窗口留着，按回执写后读结算；
  // 批量删除保留回执窗并交回资源页刷新。
  function committed(...args) {
    if (auxiliary.type === 'catalog') {
      setAuxiliary(null);
      setRevision((value) => value + 1);
      if (auxiliary.request.onCommitted) auxiliary.request.onCommitted(...args);
    } else if (auxiliary.type === 'import') {
      setAuxiliary((current) => ({ ...current, receipt: args[0] }));
    } else {
      auxiliary.request.onCommitted(...args);
    }
  }
  // 导入回执交回打开它的页面：全局日历导入交给日历页提示，其余资料导入交回资源页提示。
  function deliverImport() {
    if (auxiliary.kind === 'work_calendar') auxiliary.request.onNotice(calendarImportNotice(auxiliary.receipt));
    else auxiliary.request.onCommitted(auxiliary.receipt);
  }
  // 导入确收后的写后读结算：等打开它的页面按 request.reload 重读完（资源页的当前列表与汇总、日历页的本月与汇总），
  // 读到就关窗并交回回执；重读进行中导入窗锁住关闭，读不到窗口留着给「刷新保存结果」，手动关窗由 close 补交回执。
  // 页面自己的重读就是刷新，不再推进宿主版本让页面再读一遍。
  const settlement = useWriteSettlement(auxiliary && auxiliary.receipt ? auxiliary.receipt.receipt_ref : null, {
    read: () => auxiliary.request.reload(),
    onSettled: () => {
      setAuxiliary(null);
      deliverImport();
    },
  });
  function close() {
    if (!settlement.dismiss(deliverImport)) return;
    setAuxiliary(null);
    if (auxiliary.type === 'catalog' && auxiliary.request.onClosed) auxiliary.request.onClosed();
  }
  // 一次点击导出存盘成功后窗口带着「已交给浏览器下载…」关窗：提示交给打开它的页面，显示在那里原有的保存提示位。
  function closeFile(done) {
    close();
    if (done) auxiliary.request.onNotice(done);
  }
  return (
    <>
      {back && typeof onNavigate === 'function' && (
        <div className="toolbar" data-resource-return>
          <Button icon="arrow-left" onClick={() => onNavigate(back.view, back.context)}>
            {returnLabels[back.view] || '返回上一页'}
          </Button>
        </div>
      )}
      <ErrorBox error={target.error} />
      <ResourceWorkspace
        host={host}
        importError={settlement.error}
        onNavigate={onNavigate}
        externalRevision={revision}
        rememberEnabled={!auxiliary && !target.error}
        admittedTarget={target.error ? { context: null } : target}
        renderPart={({ onRefresh, admittedContext, rememberEnabled, returnTo }) => (
          <ProcessWorkspace
            onCommitted={onRefresh}
            onNavigate={onNavigate}
            admittedContext={admittedContext}
            rememberEnabled={rememberEnabled}
            returnTo={returnTo}
          />
        )}
        renderCalendar={({ onNotice, admittedContext, rememberEnabled, returnTo, summaryState }) => (
          <ResourceCalendar
            admittedContext={admittedContext}
            rememberEnabled={rememberEnabled}
            returnTo={returnTo}
            summaryState={summaryState}
            importError={settlement.error}
            onOpenFile={(mode, context) => host.openCalendarFile(mode, { refs: [], scope: {}, ...context, onNotice })}
          />
        )}
      />
      {auxiliary &&
        (auxiliary.type === 'catalog' ? (
          <ResourceCatalog kind={auxiliary.kind} onClose={close} onCommitted={committed} />
        ) : calendarFileKinds.includes(auxiliary.kind) ? (
          <CalendarFileActions
            kind={auxiliary.kind}
            mode={auxiliary.type}
            request={auxiliary.request}
            settlement={settlement}
            onClose={closeFile}
            onCommitted={committed}
          />
        ) : auxiliary.kind === 'operator_machine' ? (
          <RelationFileActions
            kind={auxiliary.kind}
            mode={auxiliary.type}
            request={auxiliary.request}
            settlement={settlement}
            onClose={closeFile}
            onCommitted={committed}
          />
        ) : auxiliary.kind === 'material' ? (
          <ResourceMaterialActions
            mode={auxiliary.type}
            request={auxiliary.request}
            settlement={settlement}
            onClose={closeFile}
            onCommitted={committed}
          />
        ) : (
          <ResourceFileActions
            kind={auxiliary.kind}
            mode={auxiliary.type}
            request={auxiliary.request}
            settlement={settlement}
            onClose={closeFile}
            onCommitted={committed}
          />
        ))}
    </>
  );
}

export { ResourceLive };
export default ResourceLive;
