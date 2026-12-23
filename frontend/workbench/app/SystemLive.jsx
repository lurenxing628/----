import React from './shared/runtime/react.js';
import { MetricStrip, Metric } from './shared/ui/Metric.jsx';
import { SMIcon } from './shared/ui/icons.jsx';
import { SMStatus, SMUnavailable } from './shell/SystemManagementScreen.jsx';
import { inspectEnvironment } from './shared/runtime/environment.js';
import APSWorkbenchTheme from './shared/runtime/theme.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import SystemMaintenanceAPI from './SystemMaintenanceAPI.js';
import SystemMaintenanceWorkspace from './SystemMaintenanceWorkspace.jsx';
import { Button } from './SystemMaintenanceControls.jsx';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import { useQuery } from './shared/session/query.js';

const READ_FAILED = '本机状态读取失败，请重试。',
  EXPORT_FAILED = '页面诊断导出失败，请重试。';

function SystemLive({ boot, theme, initialContext, onNavigate }) {
  const [revision, refresh] = React.useReducer((value) => value + 1, 0);
  const [start] = React.useState(() => SystemMaintenanceAPI.pageContext(initialContext));
  const [tab, setTab] = React.useState(start.tab);
  // 页面诊断导出的结果：{ text } 是已开始下载的提示，{ error } 是导出失败的原错误对象，上屏文案由 WorkbenchError 判定。
  const [notice, setNotice] = React.useState(null),
    [pageSize, setPageSize] = React.useState(start.page_size);
  // 侧栏记住所在页签、每页条数与各清单的浏览位置：用户切页签、改每页条数时解除当前条目的侧栏锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const changePageSize = (size) => {
    unlockSidebar();
    setPageSize(size);
  };
  const [recordContexts, setRecordContexts] = React.useState(start.records);
  const recordContext = React.useCallback(
    (kind, value) =>
      setRecordContexts((previous) =>
        JSON.stringify(previous[kind]) === JSON.stringify(value) ? previous : { ...previous, [kind]: value },
      ),
    [],
  );
  const [readState, setReadState] = React.useState({ suspended: true, reason: '正在查询维护状态。' });
  const readSuspended = readState.suspended;
  const onReadState = React.useCallback((suspended, reason) => setReadState({ suspended, reason }), []);
  const [local, setLocal] = React.useState(() => ({ checks: [], checkedAt: new Date().toISOString() }));
  React.useLayoutEffect(() => {
    setLocal(inspectEnvironment(globalThis));
  }, [revision]);
  // 系统管理只读本机数据；维护操作结果没确认前暂停读取，不用别的数据顶替：暂停也算换了一次读取（readSuspended 进读取身份），
  // 暂停期间没有结果，恢复后重读。重新检查期间继续显示上一次结果；出错或暂停之后不再保留。导出只读当前结果。
  const read = useQuery(
    (signal) => APSWorkbenchTransport.read(boot.overview_url, {}, { signal, timeout: 20000 }),
    [revision, readSuspended],
    { enabled: !readSuspended, keep: 'system-overview' },
  );
  const payload = read.shown,
    data = payload && payload.data,
    loading = read.loading,
    error = read.error;
  WorkbenchPageContext.useSnapshot({ tab, page_size: pageSize, records: recordContexts }, read.result !== null);
  const tabs = [
    ['overview', '概况'],
    ['backups', '备份恢复'],
    ['logs', '运行日志'],
    ['config', '配置'],
  ];
  const onTab = async (next) => {
    if (next !== tab) {
      if (!(await WorkbenchGuards.confirmLeave())) return;
      unlockSidebar();
    }
    setTab(next);
    setNotice(null);
    document.getElementById('sm-tab-' + next).focus();
  };
  const diagnosticName = '页面诊断.json';
  const exportDiagnostic = () => {
    try {
      APSWorkbenchTransport.downloadJSON(diagnosticName, {
        instance: boot.instance_label || '本机数据',
        page_check: local,
        system: read.result,
      });
      setNotice({ text: WorkbenchTerms.download_started(diagnosticName) });
    } catch (problem) {
      setNotice({ error: problem });
    }
  };
  const ready = local.checks.filter((item) => item.status === 'available').length;
  const stateLabel = (state) =>
    ({
      available: '可读取',
      empty: '暂无记录',
      partial: '需核对',
      missing: '文件夹不存在',
      error: '读取失败',
      not_read: '未读取',
    })[state] || '未知';
  return (
    <div className="sm-workbench" data-source="current" data-live="true">
      <header className="sm-header">
        <div>
          <h2 className="wb-page-title">系统管理</h2>
          <p className="wb-page-context">本机备份恢复、日志与自动维护</p>
        </div>
        <div className="sm-actions">
          <Button
            icon="refresh-cw"
            aria-label="重新检查"
            disabled={loading || readSuspended}
            onClick={() => {
              refresh();
              setNotice(null);
            }}
          />
          <Button transfer="export" disabled={read.result === null} onClick={exportDiagnostic}>
            导出页面诊断
          </Button>
        </div>
      </header>
      <div className="sm-source-bar">
        <span className="sm-source-note">
          {payload ? WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(payload.meta.as_of)) : '尚未完成读取'}
        </span>
      </div>
      <MetricStrip columns={4} className="sm-metrics">
        <Metric label="当前页面检查" value={ready + ' / ' + local.checks.length} helper="仅页面依赖与资源" />
        <Metric
          label="本机数据读取"
          value={readSuspended ? '读取已暂停' : loading ? '读取中' : error ? '读取失败' : payload ? '已连接' : '未读取'}
          helper={readSuspended ? readState.reason : '来自本机数据'}
          tone={error ? 'danger' : undefined}
        />
        <Metric
          label="数据库状态"
          value={data ? stateLabel(data.database.state) : '未读取'}
          helper="尚未执行完整性检查"
          tone={data && data.database.state === 'error' ? 'danger' : undefined}
        />
        <Metric
          label="备份校验"
          value="未校验"
          helper={data && data.backups.count != null ? data.backups.count + ' 个备份文件' : '尚未校验'}
        />
      </MetricStrip>
      {notice &&
        (notice.error ? (
          <WorkbenchError error={notice.error} fallback={EXPORT_FAILED} />
        ) : (
          <p className="sm-notice" role="status">
            {notice.text}
          </p>
        ))}
      {error && (
        <div className="sm-notice sm-tone-danger" role="alert">
          <WorkbenchError error={error} fallback={READ_FAILED} />
          <Button onClick={refresh}>重试</Button>
        </div>
      )}
      <div className="sm-tabs" role="tablist" aria-label="系统管理页签">
        {tabs.map(([key, label], index) => (
          <button
            type="button"
            className={'sm-tab' + (tab === key ? ' sm-active' : '')}
            key={key}
            id={'sm-tab-' + key}
            role="tab"
            aria-selected={tab === key}
            aria-controls={'sm-panel-' + key}
            tabIndex={tab === key ? 0 : -1}
            onClick={() => onTab(key)}
            onKeyDown={(event) => {
              if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
              event.preventDefault();
              onTab(
                tabs[
                  event.key === 'Home'
                    ? 0
                    : event.key === 'End'
                      ? tabs.length - 1
                      : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
                ][0],
              );
            }}
          >
            <SMIcon
              name={{ overview: 'circle-check', backups: 'folder-open', logs: 'history', config: 'square-pen' }[key]}
            />
            {label}
          </button>
        ))}
      </div>
      <div className="sm-tab-panel" id={'sm-panel-' + tab} role="tabpanel" aria-labelledby={'sm-tab-' + tab}>
        <SystemMaintenanceWorkspace
          tab={tab}
          theme={theme}
          onSetTheme={(value) => APSWorkbenchTheme.set(value)}
          pageSize={pageSize}
          onPageSize={changePageSize}
          revision={revision}
          onChanged={refresh}
          onReadSuspendedChange={onReadState}
          recordContexts={recordContexts}
          onRecordContext={recordContext}
          onNavigate={onNavigate}
        >
          {loading && (
            <p role="status" className="sm-note">
              正在读取本机状态…
            </p>
          )}
          <SystemLiveOverview data={data} report={local} ready={ready} onTab={onTab} loading={loading} />
        </SystemMaintenanceWorkspace>
      </div>
    </div>
  );
}

function SystemLiveOverview({ data, report, ready, onTab, loading = false }) {
  const entries = data
    ? [
        {
          tab: 'backups',
          title: '备份与恢复',
          icon: 'folder-open',
          status: data.backups.count == null ? '备份信息待核对' : data.backups.count + ' 个备份文件 · 未校验',
          description: data.backups.message,
        },
        {
          tab: 'logs',
          title: '运行日志',
          icon: 'history',
          status:
            data.logs.operation_record_count == null
              ? '操作记录数量未知'
              : data.logs.operation_record_count + ' 条操作记录',
          description: data.logs.message,
        },
        {
          tab: 'config',
          title: '自动维护规则',
          icon: 'square-pen',
          status: data.config.values
            ? '自动备份' + (data.config.values.auto_backup_enabled === 'yes' ? '已开启' : '已关闭')
            : '配置读取失败',
          description: data.config.message,
        },
      ]
    : [];
  return (
    <div className="sm-overview-layout">
      <section className="sm-section sm-maintenance">
        <div className="sm-section-head">
          <h3>本机维护事项</h3>
          <span className="sm-meta">备份、日志与维护规则</span>
        </div>
        {!data && !loading && <SMUnavailable title="本机状态未能读取">请点「重新检查」读取本机状态。</SMUnavailable>}
        {entries.map((item) => (
          <button
            key={item.tab}
            type="button"
            className="sm-work-row"
            data-sm-destination={item.tab}
            title={'查看' + item.title}
            aria-label={'查看' + item.title}
            aria-describedby={'sm-work-summary-' + item.tab}
            onClick={() => onTab(item.tab)}
          >
            <span className="sm-work-icon">
              <SMIcon name={item.icon} />
            </span>
            <span className="sm-work-copy">
              <span className="sm-work-title">{item.title}</span>
              <span className="sm-work-summary" id={'sm-work-summary-' + item.tab}>
                <strong className={data[item.tab].state === 'error' ? 'sm-tone-danger' : 'sm-meta'}>
                  {item.status}
                </strong>
                <span className="sm-work-description">{item.description}</span>
              </span>
            </span>
            <span className="sm-work-arrow" aria-hidden="true">
              <SMIcon name="chevron-right" />
            </span>
          </button>
        ))}
        <details className="sm-rules">
          <summary>最近自动维护结果</summary>
          {data &&
            data.maintenance.jobs.map((job) => (
              <p key={job.kind}>
                {
                  { auto_backup: '自动备份', auto_backup_cleanup: '备份清理', auto_log_cleanup: '操作日志清理' }[
                    job.kind
                  ]
                }
                ：{job.last_run_time ? WorkbenchFormat.dateTime(job.last_run_time) : '暂无可确认的执行时间'} ·{' '}
                {job.result
                  ? {
                      completed: '已记录完成',
                      failed: '失败',
                      partial: '部分异常',
                      skipped: '已跳过',
                      invalid: '结果异常',
                      unknown: '结果待核对',
                      not_recorded: '未留存结果',
                    }[job.result.status]
                  : '未读取结果'}
              </p>
            ))}
        </details>
      </section>
      <details className="sm-section sm-environment">
        <summary>
          页面环境自检
          <span className="sm-meta">
            {ready} / {report.checks.length} 项可用
          </span>
        </summary>
        <p className="sm-meta">检查时间 {WorkbenchFormat.instant(report.checkedAt)}</p>
        <div className="wb-table-shell wb-table-frame" data-sticky-head>
          <table className="wb-table sm-table sm-check-table">
            <caption className="wb-visually-hidden">当前页面环境检查</caption>
            <thead>
              <tr>
                <th scope="col">检查项</th>
                <th scope="col">结果</th>
                <th scope="col">检查范围</th>
              </tr>
            </thead>
            <tbody>
              {report.checks.map((item) => (
                <tr key={item.id}>
                  <th scope="row">{item.label}</th>
                  <td>
                    <SMStatus state={item.status} />
                  </td>
                  <td>{item.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </div>
  );
}

export { SystemLive };
export default SystemLive;
