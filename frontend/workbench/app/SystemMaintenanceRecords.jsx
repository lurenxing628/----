import React from './shared/runtime/react.js';
import A from './SystemMaintenanceAPI.js';
import { Confirm } from './SystemMaintenanceControls.jsx';
import SystemRestoreStatus from './SystemRestoreStatus.js';
import { SMIcon } from './shared/ui/icons.jsx';
import { pickFiles } from './shared/ui/file-input.js';
import { WorkbenchError, WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { Button, EmptyState, Pager, useFormErrorReveal } from './ResourceControls.jsx';
import { failure } from './shared/contract/kit.js';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';

const emptyFilters = { query: '', record_kind: '', type: '', status: '', level: '', file: '', start: '', end: '' };
const backupFileTypes = ['manual', 'auto', 'exit', 'before_restore', 'unknown'];
const maintenanceEventTypes = ['backup_create', 'backup_delete', 'restore', 'cleanup'];
const backupFileStatuses = ['unverified'];
const maintenanceEventStatuses = ['partial', 'skipped', 'unknown', ...Object.keys(SystemRestoreStatus.labels)];
const recordKindOptions = [
  ['', '全部'],
  ['backup_file', '备份文件'],
  ['maintenance_event', '维护事件'],
];
const backupRecordSpecs = {
  backup_file: { types: backupFileTypes, statuses: backupFileStatuses },
  maintenance_event: { types: maintenanceEventTypes, statuses: maintenanceEventStatuses },
};
const allBackupSpec = {
  types: [...backupFileTypes, ...maintenanceEventTypes],
  statuses: [...backupFileStatuses, ...maintenanceEventStatuses],
};
const logRecordSpec = { types: ['runtime', 'operation'], statuses: ['recorded'] };
function recordKindSpec(kind, recordKind) {
  if (kind === 'logs') return logRecordSpec;
  return backupRecordSpecs[recordKind] || allBackupSpec;
}
const types = {
  manual: '手动备份',
  auto: '自动备份',
  exit: '退出自动备份',
  before_restore: '恢复前保护副本',
  unknown: '类型未知',
  backup_create: '新增备份',
  backup_delete: '删除备份',
  restore: '恢复',
  cleanup: '清理',
  runtime: '运行日志',
  operation: '操作记录',
};
// 恢复各阶段的叫法只在 SystemRestoreStatus.labels 维护一份；这里只补日志、备份文件与清理记录自己的状态。
const states = {
  recorded: '已记录',
  unverified: '已保存',
  partial: '部分异常',
  skipped: '已跳过',
  unknown: '结果不确定',
  ...SystemRestoreStatus.labels,
};
const levels = { INFO: '信息', WARNING: '警告', ERROR: '错误', DEBUG: '调试', CRITICAL: '严重', UNKNOWN: '未知' };
const sources = {
  'aps.log': '主日志（aps.log）',
  'aps_error.log': '错误日志（aps_error.log）',
  'launcher.log': '启动日志（launcher.log）',
  OperationLogs: '操作记录',
};
const levelText = (value) => levels[value] || '其他级别';
const sourceText = (value) => sources[value] || '其他来源';
function Filters({ kind, value, onChange, onSubmit, onReset, loading }) {
  const select = (key, label, choices) => (
    <label className="sm-field" key={key}>
      <span>{label}</span>
      <select
        aria-label={label}
        value={value[key]}
        onChange={(event) => onChange({ ...value, [key]: event.target.value })}
      >
        <option value="">全部</option>
        {choices.map(([key, label]) => (
          <option key={key} value={key}>
            {label}
          </option>
        ))}
      </select>
    </label>
  );
  const spec = recordKindSpec(kind, value.record_kind);
  return (
    <form
      className="sm-filters"
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
    >
      <label className="sm-field sm-search">
        <span>搜索</span>
        <span className="sm-search-input">
          <SMIcon name="search" />
          <input
            type="search"
            aria-label="搜索维护记录"
            maxLength={200}
            value={value.query}
            onChange={(event) => onChange({ ...value, query: event.target.value })}
            placeholder={kind === 'logs' ? '摘要、已读取详情、来源' : '备份文件名、备注、维护编号'}
          />
        </span>
      </label>
      {select(
        'type',
        '记录类型',
        spec.types.map((key) => [key, types[key]]),
      )}
      {select(
        'status',
        '记录状态',
        spec.statuses.map((key) => [key, states[key]]),
      )}
      {kind === 'logs' && (
        <>
          {select(
            'file',
            '日志来源',
            Object.keys(sources).map((key) => [key, sourceText(key)]),
          )}
          {select(
            'level',
            '日志级别',
            Object.keys(levels).map((key) => [key, levelText(key)]),
          )}
        </>
      )}
      {['start', 'end'].map((key) => (
        <label className="sm-field" key={key}>
          <span>{key === 'start' ? '开始日期' : '结束日期'}</span>
          <input
            type="date"
            aria-label={key === 'start' ? '开始日期' : '结束日期'}
            value={value[key]}
            onChange={(event) => onChange({ ...value, [key]: event.target.value })}
          />
        </label>
      ))}
      <div className="sm-actions sm-filter-actions">
        <Button icon="x" aria-label="清除筛选" onClick={onReset} />
        <Button icon="search" type="submit" disabled={loading}>
          查询
        </Button>
      </div>
    </form>
  );
}
function Sources({ data, kind, onNavigate }) {
  if (kind === 'backups')
    return data.sources.map((item, index) => (
      <div key={index}>
        <p className="sm-note">{item.message}</p>
        {item.code && <WorkbenchReference label="校验码" value={item.code} />}
      </div>
    ));
  const labels = { available: '可读取', empty: '这段范围内暂无记录', missing: '来源不存在', error: '来源读取失败' };
  const jump = (view, label) => (
    <Button icon="chevron-right" onClick={() => onNavigate(view, {})}>
      {label}
    </Button>
  );
  return (
    <div className="sm-log-sources" aria-label="日志读取范围">
      <p className="sm-note">按条件筛选最近读取的日志。</p>
      <div className="sm-log-guidance">
        <p className="sm-note">
          操作记录主要留存系统维护、资料变更、排产设置与正式计划采用等操作历史；现场报工与外协收发各自保存独立的业务记录与更正历史，如需查阅请前往对应页面。
        </p>
        <div className="sm-actions sm-log-jumps">
          {jump('field', '查看现场报工记录')}
          {jump('outsourcing', '查看外协收发记录')}
        </div>
      </div>
      <div className="sm-source-list">
        {data.sources.map((item) => (
          <div key={item.source} className="sm-source-item">
            <strong>{sourceText(item.source)}</strong>
            <span className={['error', 'missing'].includes(item.state) ? 'sm-tone-warning' : 'sm-meta'}>
              {' '}
              · {labels[item.state]}
            </span>
            <div>
              最近 {item.window} 条 · {item.count === null ? '数量未知' : '读取 ' + item.count + ' 条'}
              {item.truncated ? ' · 已截断' : ' · 没有截断'}
            </div>
            {item.boundary_unknown && <div className="sm-tone-warning">读到的起止位置没能完整确认</div>}
            {item.message && <div className="sm-tone-warning">{item.message}</div>}
          </div>
        ))}
      </div>
    </div>
  );
}
function Detail({
  row,
  kind,
  data,
  reason,
  sharedReason,
  staleReason,
  onAction,
  onDownload,
  downloadBusy,
  downloadDisabled,
  onClose,
  autoFocus = false,
  onFocused,
}) {
  const ref = React.useRef(null),
    focused = React.useRef(onFocused);
  focused.current = onFocused;
  const file = kind === 'backups' && row.record_kind === 'backup_file',
    event = kind === 'backups' && !file;
  // 恢复、删除都用这一行的票：票被判过期时只在这里说一次，两个按钮只留悬停说明。
  const rowStale = file && !reason ? staleReason(row) : '';
  const restoreReason = file ? reason || rowStale || A.blocked(data, 'restore') : '',
    deleteReason = file ? reason || rowStale || A.blocked(data, 'delete') : '';
  const display = (value) => (value === sharedReason || value === rowStale ? 'tooltip' : 'inline');
  React.useLayoutEffect(() => {
    if (!autoFocus) return;
    ref.current.focus({ preventScroll: true });
    const pageContent = ref.current.closest('.page-content');
    if (pageContent) {
      const bounds = pageContent.getBoundingClientRect();
      const rect = ref.current.getBoundingClientRect();
      if (rect.top < bounds.top || rect.bottom > bounds.bottom) ref.current.scrollIntoView({ block: 'nearest' });
    }
    if (focused.current) focused.current();
  }, [row.key, autoFocus]);
  return (
    <section
      className="sm-detail"
      role="region"
      aria-label={kind === 'logs' ? '日志详情' : file ? '备份详情' : '维护事件详情'}
      tabIndex={-1}
      ref={ref}
      onKeyDown={(event) => {
        if (
          event.key !== 'Escape' ||
          event.defaultPrevented ||
          event.target.closest('[data-wb-table-filter],.wb-control-popup,[role="dialog"]')
        )
          return;
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }}
    >
      <div className="sm-section-head">
        <h3 className="sm-detail-title">{kind === 'logs' ? '日志详情' : file ? row.filename : row.summary}</h3>
        <Button icon="x" aria-label="关闭详情" onClick={onClose} />
      </div>
      <div className="sm-detail-meta">
        <time>{row.time ? WorkbenchFormat.dateTime(row.time) : '时间未识别'}</time>
        <span>{types[row.type]}</span>
        <span>
          {kind === 'logs'
            ? sourceText(row.file) + ' · ' + levelText(row.level) + ' · 已记录'
            : file
              ? row.size_bytes + ' 字节'
              : states[row.status]}
        </span>
      </div>
      {event && (
        <>
          <p className="sm-note">
            {
              {
                external_maintenance_journal: '维护记录',
                operation_audit: '操作记录',
                latest_job_state_only: '仅最近一次维护状态',
              }[row.event_source]
            }
          </p>
          <WorkbenchReference label="维护事件编号" value={row.event_ref} />
        </>
      )}
      {row.note && <p className="sm-note">备份备注：{row.note}</p>}
      <p className="sm-detail-summary">{row.summary}</p>
      {row.body && <pre className="sm-detail-body">{row.body}</pre>}
      {row.content_truncated && <p className="sm-tone-warning">本条详情已截断，不是完整原始内容。</p>}
      {file && (
        <>
          {rowStale && (
            <p className="sm-note" role="status">
              {rowStale}
            </p>
          )}
          <div className="sm-actions">
            <Button
              transfer="export"
              disabled={!!reason || downloadDisabled}
              busy={downloadBusy}
              onClick={() => onDownload(row)}
            >
              下载备份
            </Button>
            <Button
              icon="rotate-ccw"
              reason={restoreReason}
              reasonDisplay={display(restoreReason)}
              onClick={() => onAction('restore', row)}
            >
              恢复备份
            </Button>
            <Button
              icon="trash-2"
              className="btn danger"
              reason={deleteReason}
              reasonDisplay={display(deleteReason)}
              onClick={() => onAction('delete', row)}
            >
              删除备份
            </Button>
          </div>
        </>
      )}
    </section>
  );
}
function SystemMaintenanceRecords({
  kind,
  pageSize,
  onPageSize,
  revision,
  command,
  active,
  initialContext,
  onReadContext,
  onNavigate,
}) {
  // 侧栏记忆（records 键）：用户主动筛选、切记录视角、翻页或选中/关闭一条记录时解除当前条目的侧栏锁（见 WorkbenchPageContext.usePageLocate）；
  // 刷新清单只在它真的挪动了记住的位置（原先不在第 1 页或有选中记录）时解锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const initialFilters = { ...emptyFilters, ...initialContext.filters };
  const [draft, setDraft] = React.useState(initialFilters),
    [filters, setFilters] = React.useState(initialFilters);
  const [page, setPage] = React.useState(initialContext.page),
    [logWindowRef, setLogWindowRef] = React.useState(''),
    [refresh, reload] = React.useReducer((value) => value + 1, 0);
  const [selection, setSelection] = React.useState(initialContext.selection),
    [confirm, setConfirm] = React.useState(null);
  const [filterError, setFilterError] = React.useState(null),
    [transfer, setTransfer] = React.useState(null),
    [importBusy, setImportBusy] = React.useState(false),
    [importError, setImportError] = React.useState(null),
    [importedFile, setImportedFile] = React.useState('');
  const [detailFocus, setDetailFocus] = React.useState(false);
  const sectionRef = React.useRef(null),
    filterErrorRef = React.useRef(null),
    transferErrorRef = React.useRef(null),
    importInputRef = React.useRef(null),
    detailOpenerRef = React.useRef(null);
  const transferSeq = React.useRef(0),
    transferController = React.useRef(null),
    importController = React.useRef(null),
    importBusyRef = React.useRef(false),
    alive = React.useRef(true);
  const queryParams =
    kind === 'logs'
      ? { ...filters, page, page_size: pageSize, ...(logWindowRef ? { log_window_ref: logWindowRef } : {}) }
      : { ...filters, page, page_size: pageSize };
  const queryKey = JSON.stringify([kind, filters, page, pageSize, logWindowRef, revision, refresh]);
  async function loadRecords(signal) {
    if (kind !== 'logs' || logWindowRef || page <= 1) return A.read(kind, queryParams, signal);
    const first = await A.read('logs', { ...filters, page: 1, page_size: pageSize }, signal);
    if (signal.aborted) throw new DOMException('读取已取消', 'AbortError');
    const targetPage = Math.min(page, first.data.page.pages);
    if (targetPage === 1) return first;
    return A.read(
      'logs',
      { ...filters, page: targetPage, page_size: pageSize, log_window_ref: first.data.log_window_ref },
      signal,
    );
  }
  const request = useQuery(loadRecords, [queryKey], { enabled: active });
  const payload = request.result,
    data = payload && payload.data;
  const effectivePage = data ? data.page.number : page;
  const matches =
    selection && data
      ? data.rows.filter(
          (row) =>
            row.key === selection.key &&
            (kind !== 'backups' ||
              (row.record_kind === selection.record_kind &&
                (row.record_kind !== 'backup_file' ||
                  !selection.backup_ref ||
                  row.backup_ref === selection.backup_ref))),
        )
      : [];
  const selected = matches.length === 1 ? matches[0] : null;
  const selectedBackupRef = selected && selected.record_kind === 'backup_file' ? selected.backup_ref : null;
  function abortTransfer() {
    if (transferController.current) {
      transferController.current.abort();
      transferController.current = null;
    }
    transferSeq.current++;
    if (alive.current) setTransfer((current) => (current && current.busy ? null : current));
  }
  function abortImport() {
    if (importController.current) {
      importController.current.abort();
      importController.current = null;
    }
    importBusyRef.current = false;
    if (alive.current) setImportBusy(false);
  }
  function setSelected(row) {
    if (!row) setDetailFocus(false);
    const nextBackupRef = row && kind === 'backups' && row.record_kind === 'backup_file' ? row.backup_ref : null;
    if (transfer && transfer.busy && transfer.backupRef !== null && transfer.backupRef !== nextBackupRef)
      abortTransfer();
    setSelection(
      row
        ? {
            key: row.key,
            ...(kind === 'backups'
              ? {
                  record_kind: row.record_kind,
                  ...(row.record_kind === 'backup_file' ? { backup_ref: row.backup_ref } : {}),
                }
              : {}),
          }
        : null,
    );
  }
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      abortTransfer();
      abortImport();
    };
  }, []);
  React.useEffect(() => {
    if (!active) {
      abortTransfer();
      abortImport();
    }
  }, [active]);
  React.useEffect(() => () => abortTransfer(), [request.identity]);
  React.useEffect(() => {
    if (transfer && transfer.busy && transfer.backupRef !== null && transfer.backupRef !== selectedBackupRef)
      abortTransfer();
  }, [selectedBackupRef, transfer]);
  React.useEffect(() => {
    if (!data || !selection) return;
    if (!selected) setSelected(null);
    else if (kind === 'backups' && selected.record_kind === 'backup_file' && !selection.backup_ref)
      setSelected(selected);
  }, [data, selected, selection, kind]);
  const previousVersion = React.useRef(revision + ':' + pageSize);
  React.useEffect(() => {
    const next = revision + ':' + pageSize;
    if (previousVersion.current === next) return;
    previousVersion.current = next;
    abortTransfer();
    setPage(1);
    setLogWindowRef('');
    setSelected(null);
    setConfirm(null);
  }, [revision, pageSize]);
  const savedSelection = selected
    ? { key: selected.key, ...(kind === 'backups' ? { record_kind: selected.record_kind } : {}) }
    : null;
  const savedScope = JSON.stringify({ filters, page: effectivePage, selection: savedSelection });
  React.useLayoutEffect(() => {
    if (active && data)
      onReadContext(kind, { filters: { ...filters }, page: effectivePage, selection: savedSelection });
  }, [onReadContext, kind, active, !!data, savedScope]);
  React.useEffect(() => {
    if (!active || command.locked) setConfirm(null);
  }, [active, command.locked]);
  const hasFilter = Object.values(filters).some(Boolean);
  const ownedTransfer =
    transfer &&
    transfer.identity === request.identity &&
    (transfer.backupRef === null ||
      Boolean(selected && selected.record_kind === 'backup_file' && selected.backup_ref === transfer.backupRef))
      ? transfer
      : null;
  const downloadBusy = Boolean(ownedTransfer && ownedTransfer.busy);
  const importNotice = importedFile
    ? hasFilter && !(data && data.rows.some((r) => r.record_kind === 'backup_file' && r.filename === importedFile))
      ? '已导入备份 ' + importedFile + '；当前开启了筛选条件，若列表未显示请点“清除筛选”后选中恢复。'
      : '已导入备份 ' + importedFile + '，可在下方列表中选中后点击“恢复备份”。'
    : '';
  const notice = importNotice || (ownedTransfer ? ownedTransfer.notice : '');
  const transferError = ownedTransfer ? ownedTransfer.error : null;
  const transferStale = Boolean(transferError && transferError.code === 'snapshot_stale');
  useFormErrorReveal({ error: filterError, scopeRef: sectionRef, feedbackRef: filterErrorRef, active });
  useFormErrorReveal({
    error: [transferError, importError],
    scopeRef: sectionRef,
    feedbackRef: transferErrorRef,
    active,
  });
  async function runTransfer(backupRef, action) {
    if (transferStale) return;
    abortTransfer();
    setImportError(null);
    setImportedFile('');
    const controller = new AbortController();
    transferController.current = controller;
    const id = ++transferSeq.current,
      identity = request.identity;
    setTransfer({ id, identity, backupRef, busy: true, error: null, notice: '' });
    try {
      const file = await action(controller.signal);
      if (!alive.current || controller.signal.aborted || transferController.current !== controller || !file) return;
      setTransfer((current) =>
        current && current.id === id
          ? {
              ...current,
              busy: false,
              notice: '已生成并交给浏览器下载：' + file.filename + '（' + file.bytes + ' 字节）。',
            }
          : current,
      );
    } catch (problem) {
      if (
        !alive.current ||
        controller.signal.aborted ||
        transferController.current !== controller ||
        problem.name === 'AbortError'
      )
        return;
      setTransfer((current) => (current && current.id === id ? { ...current, busy: false, error: problem } : current));
    } finally {
      if (transferController.current === controller) transferController.current = null;
    }
  }
  // 读取筛选的本地拦截：后端 query_input 用同一规则拒绝（同文案、不带字段路径）；先在这里拦住，草稿、视角和当前清单留在原位，也不发一次必然 422 的读取。
  function apply(value) {
    if (value.start && value.end && value.start > value.end) {
      setFilterError(failure('开始日期不能晚于结束日期。'));
      return;
    }
    unlockSidebar();
    const next = { ...value };
    abortTransfer();
    setFilterError(null);
    setTransfer(null);
    setImportError(null);
    setImportedFile('');
    setDraft(next);
    setFilters(next);
    setPage(1);
    setLogWindowRef('');
    setSelected(null);
    reload();
  }
  function changePage(next) {
    unlockSidebar();
    abortTransfer();
    setPage(next);
    setLogWindowRef(kind === 'logs' && data ? data.log_window_ref : '');
    setSelected(null);
    setFilterError(null);
    setTransfer(null);
    setImportError(null);
    setImportedFile('');
  }
  function chooseRecord(row, trigger = null) {
    unlockSidebar();
    setImportError(null);
    setImportedFile('');
    if (row) {
      detailOpenerRef.current = trigger;
      setDetailFocus(true);
    } else {
      setDetailFocus(false);
    }
    setSelected(row);
  }
  function closeDetail() {
    const previous =
      (detailOpenerRef.current && detailOpenerRef.current.isConnected ? detailOpenerRef.current : null) ||
      (sectionRef.current && sectionRef.current.querySelector('tr[data-selected="true"] .wb-col-actions button'));
    detailOpenerRef.current = null;
    chooseRecord(null);
    queueMicrotask(() => {
      if (
        previous &&
        previous.isConnected &&
        !previous.disabled &&
        previous.getClientRects().length &&
        !document.querySelector('[role="dialog"][aria-modal="true"]')
      )
        previous.focus({ preventScroll: true });
    });
  }
  // 刷新清单回到第 1 页、放弃旧日志窗并收起选中记录：已在第 1 页且没有选中记录时记住的位置不变，原地刷新保锁。
  function refreshList() {
    if (effectivePage !== 1 || selection) unlockSidebar();
    abortTransfer();
    setFilterError(null);
    setTransfer(null);
    setImportError(null);
    setImportedFile('');
    setPage(1);
    setLogWindowRef('');
    setSelected(null);
    reload();
    if (kind === 'backups' && command.pendingFile) command.verifyPendingFile();
  }
  async function handleImportFileChange(event) {
    const files = pickFiles(event);
    const file = files[0];
    if (!file || importBusyRef.current) return;
    command.clearOutcome();
    abortTransfer();
    setFilterError(null);
    setTransfer(null);
    setImportError(null);
    setImportedFile('');
    importBusyRef.current = true;
    setImportBusy(true);
    const controller = new AbortController();
    importController.current = controller;
    try {
      const imported = await A.importBackup(file, controller.signal);
      if (!alive.current || controller.signal.aborted || importController.current !== controller) return;
      importController.current = null;
      importBusyRef.current = false;
      setImportBusy(false);
      refreshList();
      setImportedFile(imported.filename);
    } catch (problem) {
      if (
        !alive.current ||
        controller.signal.aborted ||
        importController.current !== controller ||
        problem.name === 'AbortError'
      )
        return;
      setImportError(problem);
    } finally {
      if (importController.current === controller) {
        importController.current = null;
        importBusyRef.current = false;
        if (alive.current) setImportBusy(false);
      }
    }
  }
  function download(format) {
    return runTransfer(null, (signal) =>
      A.download(format, { ...filters, page: 1, page_size: pageSize, log_window_ref: data.log_window_ref }, signal),
    );
  }
  function downloadBackup(row) {
    return runTransfer(row.backup_ref, (signal) => A.downloadBackup(row, {}, signal));
  }
  function switchRecordKind(nextKind) {
    const spec = recordKindSpec(kind, nextKind);
    const nextType = spec.types.includes(draft.type) ? draft.type : '';
    const nextStatus = spec.statuses.includes(draft.status) ? draft.status : '';
    apply({ ...draft, record_kind: nextKind, type: nextType, status: nextStatus });
  }
  const writeReason = command.lockedReason || (!data ? '请先读取有效的备份清单。' : '');
  const sharedReason = kind === 'backups' ? writeReason || (data && data.capabilities.blocked_reason) || '' : '';
  const staleReason = () => (command.isBackupsStale(payload) ? '这份备份清单已过期，请先点「刷新清单」后再操作。' : '');
  const importReason = kind === 'backups' && !request.loading ? sharedReason : '';
  const createReason = kind === 'backups' && !request.loading ? sharedReason || A.blocked(data, 'create') : '';
  // 恢复、删除只由备份文件详情发起（Detail 只给 backup_file 渲染这两个按钮）。
  const ask = (action, row) => setConfirm({ action, row });
  return (
    <section
      ref={sectionRef}
      className="sm-section"
      aria-label={kind === 'logs' ? '运行日志与操作记录' : '备份与维护记录'}
    >
      <div className="sm-section-head">
        <h3>{kind === 'logs' ? '运行日志与操作记录' : '备份与维护记录'}</h3>
        <div className="sm-actions">
          <Button icon="refresh-cw" disabled={request.loading || importBusy} onClick={refreshList}>
            刷新清单
          </Button>
          {kind === 'backups' ? (
            <>
              <input
                ref={importInputRef}
                type="file"
                accept=".db,.sqlite,.sqlite3,application/octet-stream"
                hidden
                disabled={importBusy || Boolean(importReason)}
                onChange={handleImportFileChange}
              />
              <Button
                transfer="import"
                disabled={request.loading || importBusy}
                busy={importBusy}
                reason={importReason}
                reasonDisplay="tooltip"
                onClick={() => {
                  if (importBusyRef.current) return;
                  if (importInputRef.current) importInputRef.current.click();
                }}
              >
                导入本地备份
              </Button>
              <Button
                icon="plus"
                className="btn primary"
                disabled={request.loading || importBusy}
                reason={createReason}
                reasonDisplay="tooltip"
                onClick={() => ask('create', null)}
              >
                新增备份
              </Button>
            </>
          ) : (
            <>
              <Button
                transfer="export"
                disabled={!data || transferStale || downloadBusy}
                onClick={() => download('csv')}
              >
                导出这段日志 CSV
              </Button>
              <Button
                transfer="export"
                disabled={!data || transferStale || downloadBusy}
                onClick={() => download('zip')}
              >
                导出诊断包
              </Button>
            </>
          )}
        </div>
      </div>
      {kind === 'backups' && (
        <div className="sm-view-switch" role="group" aria-label="记录视角">
          {recordKindOptions.map(([value, label]) => (
            <Button
              key={value || 'all'}
              aria-pressed={filters.record_kind === value}
              data-wb-print-value={filters.record_kind === value ? '' : undefined}
              onClick={() => switchRecordKind(value)}
            >
              {label}
            </Button>
          ))}
        </div>
      )}
      <Filters
        kind={kind}
        value={draft}
        onChange={setDraft}
        onSubmit={() => apply(draft)}
        loading={request.loading}
        onReset={() => apply(emptyFilters)}
      />
      <WorkbenchError ref={filterErrorRef} error={request.error || filterError} />
      <WorkbenchError ref={transferErrorRef} error={importError || transferError} />
      {notice && (
        <p className="sm-notice" role="status">
          {notice}
        </p>
      )}
      {kind === 'backups' && importBusy && (
        <p className="sm-note" role="status">
          正在导入本地备份…
        </p>
      )}
      {kind === 'logs' && downloadBusy && (
        <p className="sm-note" role="status">
          正在导出日志文件…
        </p>
      )}
      {createReason && (
        <p className="sm-note" role="status">
          {sharedReason || '无法新增备份：' + createReason}
        </p>
      )}
      {request.loading && (
        <p className="sm-note" role="status">
          正在读取{kind === 'logs' ? '日志' : '备份清单'}…
        </p>
      )}
      {data && (
        <>
          <Sources data={data} kind={kind} onNavigate={onNavigate} />
          <div className="sm-meta">{WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(payload.meta.as_of))}</div>
          {data.rows.length ? (
            <div className="wb-table-shell wb-table-frame" data-sticky-head="true" data-sticky-actions="true">
              <table className={'wb-table sm-table sm-record-table sm-' + kind + '-table'}>
                <caption className="wb-visually-hidden">
                  {kind === 'logs' ? '已读取的运行日志与操作记录' : '备份文件及恢复、清理事件'}
                </caption>
                <thead>
                  <tr>
                    <th scope="col" className="wb-col-key">
                      时间
                    </th>
                    <th scope="col">类型</th>
                    <th scope="col">状态</th>
                    {kind === 'logs' && <th scope="col">级别</th>}
                    <th scope="col">{kind === 'logs' ? '摘要 / 来源' : '文件'}</th>
                    {kind === 'backups' && <th scope="col">大小</th>}
                    <th scope="col" className="wb-col-actions">
                      详情
                    </th>
                  </tr>
                </thead>
                {/* 键盘停靠点只留行尾的「详情」按钮；整行仍可用鼠标点开。 */}
                <tbody>
                  {data.rows.map((row) => (
                    <tr
                      key={row.key}
                      className="sm-record-row"
                      data-selected={row === selected}
                      data-record-kind={row.record_kind}
                      onClick={(event) => {
                        command.clearOutcome();
                        chooseRecord(row, event.currentTarget.querySelector('.wb-col-actions button'));
                      }}
                    >
                      <td className="wb-col-key">
                        <time className="sm-time">{row.time ? WorkbenchFormat.dateTime(row.time) : '时间未识别'}</time>
                      </td>
                      <td>{types[row.type]}</td>
                      <td>
                        <span className="sm-status sm-tone-neutral">
                          {kind === 'logs' ? '已记录' : states[row.status]}
                        </span>
                      </td>
                      {kind === 'logs' && (
                        <td>
                          <span className={'sm-level sm-level-' + row.level}>{levelText(row.level)}</span>
                        </td>
                      )}
                      <td>
                        <div className="sm-summary">
                          <strong className="sm-summary-title">{row.summary}</strong>
                          {kind === 'logs' && (
                            <small>
                              {sourceText(row.file)}
                              {row.content_truncated ? ' · 详情已截断' : ''}
                            </small>
                          )}
                          {kind === 'backups' && row.note && <small className="sm-backup-note">备注：{row.note}</small>}
                        </div>
                      </td>
                      {kind === 'backups' && (
                        <td className="sm-col-size">
                          {row.record_kind === 'backup_file'
                            ? WorkbenchFormat.number(row.size_bytes / 1024, { digits: 1 }) + ' KB'
                            : '事件记录'}
                        </td>
                      )}
                      <td className="wb-col-actions">
                        <Button
                          icon="chevron-right"
                          className="mini"
                          aria-label={'查看详情 ' + row.summary}
                          aria-expanded={row === selected}
                          onClick={(event) => {
                            event.stopPropagation();
                            command.clearOutcome();
                            chooseRecord(row, event.currentTarget);
                          }}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState
              kind={hasFilter ? 'filtered' : 'empty'}
              title="当前筛选下暂无记录"
              hint={
                kind === 'logs'
                  ? '只看已读取的那段日志；来源缺失和读取失败另行列出。'
                  : '只看已读取的备份文件、恢复事件和清理记录。'
              }
              action={hasFilter ? <Button onClick={() => apply(emptyFilters)}>清除筛选</Button> : undefined}
            />
          )}
        </>
      )}
      <div className="sm-pager">
        <Pager
          page={data ? data.page : { number: page, size: pageSize }}
          sizes={[10, 25, 50]}
          unit="条"
          onSize={onPageSize}
          onPage={changePage}
          disabled={!data}
          busy={request.loading}
          label=""
          sizeLabel="每页数量"
        />
      </div>
      {selected && (
        <Detail
          key={selected.key}
          row={selected}
          kind={kind}
          data={data}
          reason={writeReason}
          sharedReason={sharedReason}
          staleReason={staleReason}
          onAction={ask}
          onDownload={downloadBackup}
          downloadBusy={downloadBusy}
          downloadDisabled={importBusy || transferStale}
          autoFocus={detailFocus}
          onFocused={() => setDetailFocus(false)}
          onClose={closeDetail}
        />
      )}
      {confirm && (
        <Confirm
          {...confirm}
          reason={writeReason || A.blocked(data, confirm.action)}
          onClose={() => setConfirm(null)}
          onConfirm={(options) => {
            // 有原因时确认按钮已被同一个 reason 禁用，这里不会带着原因进来。
            const { action, row } = confirm;
            setConfirm(null);
            const note = action === 'create' ? options.note : '';
            const actionInput = row ? { backup_ref: row.backup_ref } : note ? { note } : {};
            command.execute(action, payload, actionInput, row ? { filename: row.filename } : null);
          }}
        />
      )}
    </section>
  );
}

export { SystemMaintenanceRecords };
export default SystemMaintenanceRecords;
