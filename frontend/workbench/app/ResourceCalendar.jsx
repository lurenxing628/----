import React from './shared/runtime/react.js';
import K from './CalendarContract.js';
import C from './resource-contract.js';
import APSResourceAPI from './resource-api.js';
import S from './shared/session/command-session.js';
import { useQuery } from './shared/session/query.js';
import { pageReadError, useWriteSettlement } from './shared/session/write-settlement.js';
import { Button, ErrorBox, Modal, EmptyState } from './ResourceControls.jsx';
import { Policy } from './CalendarFields.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import CalendarDefaultsDialog from './CalendarDefaultsDialog.jsx';
import CalendarDayDialog from './CalendarDayDialog.jsx';
import CalendarRangeDialog from './CalendarRangeDialog.jsx';
import { SavedNotice, savedNotice } from './ResourceForms.jsx';
import { failure, thisMonth } from './shared/contract/kit.js';

function DefaultRules({ value }) {
  const standardText = WorkbenchFormat.hoursMinutes(value.standard_hours.value);
  const holidayText = WorkbenchFormat.efficiency(value.holiday_default_efficiency.value);
  return (
    <>
      <p>
        未单独设置的日期按默认规则排产。标准工时 / 日：{standardText}；假期录入默认效率：{holidayText}。
      </p>
      <p className="muted">{value.basis}</p>
    </>
  );
}
// summaryState 是宿主的资料汇总读取（含默认规则）；本页写入或导入日历后连同本月一起重读它（reloadAfterWrite）。
function ResourceCalendar({
  admittedContext,
  onOpenFile,
  rememberEnabled = true,
  returnTo,
  summaryState,
  importError,
}) {
  const [month, setMonth] = React.useState(() =>
    admittedContext
      ? { year: Number(admittedContext.month.slice(0, 4)), month: Number(admittedContext.month.slice(5, 7)) }
      : thisMonth(),
  );
  const [dialog, setDialog] = React.useState(null),
    [notice, setNotice] = React.useState(null);
  const api = APSResourceAPI.forNamespace('calendar'),
    command = S.useCommand(api);
  // 侧栏记住所看的月份：用户翻月时解除当前条目的侧栏锁；打开某一天是跨页定位（date），不进侧栏记忆。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  function changeMonth(next) {
    unlockSidebar();
    setMonth(next);
  }
  const [navigationError, setNavigationError] = React.useState(null),
    located = React.useRef(false);
  // 刷新本月时继续显示同月数据并标 aria-busy；翻月时不把旧月网格放到新标题下：保留键是年月。
  const request = useQuery((signal) => api.query(K.path + '/month', month, signal), [month.year, month.month], {
    keep: month.year + '-' + month.month,
  });
  // 整月读取归本页持有：单日窗重读整月成功即发布到这里，失败也记在这里，关窗重开仍然作数；
  // 月读换身份（翻月、刷新、保存后重读）就以新读取为准，之前的发布与失败一并失效。
  const [monthOverride, setMonthOverride] = React.useState({ source: null, current: null, loadFailed: false });
  const overrideMatches = monthOverride.source === request.result;
  const result = overrideMatches && monthOverride.current ? monthOverride.current : request.result;
  const monthLoadFailed = overrideMatches ? monthOverride.loadFailed : false;
  const publishMonth = React.useCallback(
    (next) => setMonthOverride({ source: request.result, current: next, loadFailed: false }),
    [request.result],
  );
  const failMonth = React.useCallback(
    () =>
      setMonthOverride((prev) => ({
        source: request.result,
        current: prev.source === request.result ? prev.current : null,
        loadFailed: true,
      })),
    [request.result],
  );
  const data = result && result.data;
  // 网格与统计画当前读取；同月重读期间 current 为空，用过渡展示值继续画（此时格子禁点）。
  const shownMonth = result || request.shown,
    view = shownMonth && shownMonth.data;
  const summary = summaryState,
    rules = summary.result && summary.result.data;
  // 正在查看的日期（单日详情窗开着时）：页面快照记它（date），网格上它标 aria-current；关窗、改去维护这一天后都不再标。
  const viewedDate = dialog && dialog.mode === 'view' ? dialog.day.date : null;
  WorkbenchPageContext.useSnapshot(
    {
      source: 'production',
      kind: 'calendar',
      month: String(month.year).padStart(4, '0') + '-' + String(month.month).padStart(2, '0'),
      ...(viewedDate ? { date: viewedDate } : {}),
      ...(returnTo ? { return_to: returnTo } : {}),
    },
    rememberEnabled && !!data && !navigationError && command.phase === 'idle' && (!dialog || dialog.mode === 'view'),
  );
  React.useEffect(() => {
    if (!admittedContext || located.current || !data || command.phase !== 'idle') return;
    located.current = true;
    if (admittedContext.date) {
      const day = data.days.find((row) => row.date === admittedContext.date);
      if (!day || !day.explicit) {
        setNavigationError(failure('这一天的单独设置已不存在。'));
        return;
      }
      setDialog({ mode: 'view', day });
    }
  }, [data, command.phase, admittedContext]);
  // 本页写入（保存窗确收、日历文件导入确收）后的重读：本月与宿主的资料汇总（默认规则）都读到才算刷新完。
  function reloadAfterWrite() {
    return Promise.all([request.reloadAndWait(), summary.reloadAndWait()]);
  }
  const notify = () => setNotice(savedNotice(command.intent.kind, command.intent.action, command.result));
  // 保存确收后的写后读结算：按这次回执重读本月与资料汇总，重读进行中各窗锁住关闭；读到后默认工作时间与批量维护关窗并给保存提示，
  // 单日窗留着显示最新的这一天。读不到时窗口留着给「刷新保存结果」，手动关窗由 close 补交保存提示。
  const settlement = useWriteSettlement(command.phase === 'done' ? command.result.receipt_ref : null, {
    read: reloadAfterWrite,
    onSettled: () => {
      if (dialog.mode === 'day') return;
      notify();
      finish();
    },
  });
  const windowError = settlement.error || importError;
  const blocked = command.busy || command.phase === 'done';
  function open(next) {
    if (!blocked) setDialog(next);
  }
  // 复位命令并关窗：命令复位后回执清空，在途重读随之取消，晚到的结果不会关掉之后打开的窗口。
  function finish() {
    if (!command.reset()) return;
    setDialog(null);
  }
  // 手动关窗：重读进行中不许关；单日窗本就留着看当天，不给提示；其余窗口读回失败时关窗，补交这张回执的保存提示（只交一次）。
  function close() {
    if (command.busy) return;
    if (
      !settlement.dismiss(() => {
        if (dialog.mode !== 'day') notify();
      })
    )
      return;
    finish();
  }
  const stats = [
    ['work_days', '本月工作日', 'primary'],
    ['configured', '已单独设置', 'ok'],
    ['overrides', '调休 / 加班', 'warn'],
    ['weekend_rest', '周末休息', 'neutral'],
  ];
  return (
    <section className="resource-calendar" aria-label="工作日历">
      <div className="chead wb-page-heading">
        <div>
          <h2>工作日历</h2>
          <p className="cdesc">全局工作时间、效率与可排产范围</p>
        </div>
      </div>
      <div className="statline wb-metrics" style={{ '--wb-columns': 4 }}>
        {stats.map(([key, label, tone]) => (
          <div key={key} className="stat wb-metric" data-tone={tone}>
            <span className="sl wb-metric-label">{label}</span>
            <span className="sv wb-metric-value">
              {view ? WorkbenchFormat.number(view.stats[key], { digits: 0 }) : '未读取'}
            </span>
          </div>
        ))}
      </div>
      {notice && <SavedNotice notice={notice} onClose={() => setNotice(null)} />}
      <ErrorBox error={pageReadError(request.error, windowError)} />
      <ErrorBox error={navigationError} />
      <div className="cal-wrap">
        <div className="cal-panel">
          <div className="cal-top">
            <Button
              className="cal-nav"
              icon="chevron-left"
              aria-label="上一月"
              disabled={blocked || request.loading || !data || !data.previous_month}
              onClick={() => changeMonth(data.previous_month)}
            />
            <span className="cal-title">
              {month.year} 年 {month.month} 月
            </span>
            <Button
              className="cal-nav"
              icon="chevron-right"
              aria-label="下一月"
              disabled={blocked || request.loading || !data || !data.next_month}
              onClick={() => changeMonth(data.next_month)}
            />
            <Button
              className="cal-nav cal-today-btn"
              title="回到本月"
              style={{ width: 'auto' }}
              disabled={blocked}
              onClick={() => {
                const next = thisMonth();
                if (month.year === next.year && month.month === next.month) request.reload();
                else changeMonth(next);
              }}
            >
              本月
            </Button>
            <Button
              icon="refresh-cw"
              aria-label="刷新本月"
              busy={request.loading}
              disabled={blocked}
              onClick={() => {
                request.reload();
                if (summary.error) summary.reload();
              }}
            />
            <span className="tb-spacer" style={{ flex: 1 }} />
            <Button
              icon="file-input"
              transfer="import"
              disabled={blocked || !data || request.loading}
              onClick={() => onOpenFile('import', { month, reload: reloadAfterWrite })}
            >
              导入日历
            </Button>
            <Button
              icon="file-output"
              transfer="export"
              disabled={blocked || !data || request.loading}
              onClick={() => onOpenFile('export', { month })}
            >
              导出日历
            </Button>
            <Button
              icon="calendar-days"
              className="btn cal-batch"
              disabled={blocked || !data || request.loading}
              onClick={() => open({ mode: 'range' })}
            >
              批量维护
            </Button>
          </div>
          {request.loading && !view && <EmptyState kind="loading" title="正在读取工作日历…" />}
          {request.loading && view && (
            <p role="status" className="muted">
              正在刷新工作日历…
            </p>
          )}
          {view && (
            <div className="cal-grid-scroll">
              <div className="cal-grid" aria-busy={request.loading}>
                {['一', '二', '三', '四', '五', '六', '日'].map((day) => (
                  <div className="cal-wd" key={day}>
                    {day}
                  </div>
                ))}
                {C.monthGrid(view.days).map((row, index) => {
                  if (!row) return <div key={'empty-' + index} className="cal-cell empty" />;
                  const meta = K.tag(row);
                  return (
                    <button
                      key={row.date}
                      type="button"
                      className={'cal-cell ' + meta.tone + (row.is_today ? ' today' : '')}
                      style={{ minWidth: 0, textAlign: 'left', color: 'inherit', fontFamily: 'inherit' }}
                      disabled={blocked || request.loading}
                      data-calendar-date={row.date}
                      aria-current={viewedDate === row.date ? 'date' : undefined}
                      aria-label={row.date + ' ' + (row.explicit ? '单独设置' : '默认规则') + ' ' + meta.text}
                      title={row.date + ' · ' + (row.explicit ? '单独设置' : '默认规则')}
                      onClick={() => open({ mode: 'day', day: row })}
                    >
                      <span className="d">{row.day}</span>
                      <span className="tag" style={{ whiteSpace: 'normal', overflowWrap: 'anywhere' }}>
                        {meta.text}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </div>
        <div className="cal-panel cal-side">
          <h3>图例</h3>
          <div className="cal-leg">
            <div>
              <span className="sw cfg" />
              已单独设置工时
            </div>
            <div>
              <span className="sw rest" />
              调休 / 加班
            </div>
            <div>
              <span className="sw we" />
              周末（默认非工作）
            </div>
          </div>
          <h3>默认规则</h3>
          {data && data.default_periods && (
            <p>
              {K.periodsText(data.default_periods)} ·{' '}
              {WorkbenchFormat.hoursMinutes(K.periodHours(data.default_periods))}
            </p>
          )}
          <Button
            icon="square-pen"
            disabled={blocked || !data || request.loading}
            onClick={() => open({ mode: 'defaults' })}
          >
            修改默认工作时间
          </Button>
          {rules && rules.calendar ? (
            <DefaultRules value={rules.calendar} />
          ) : summary.loading ? (
            <p role="status">正在读取默认规则…</p>
          ) : (
            <p>默认规则暂无数据</p>
          )}
          <ErrorBox error={pageReadError(summary.error, windowError)} />
          <h3>规则来源</h3>
          <p>本页维护全局工作日历；{WorkbenchTerms.personal_calendar}和班次单独设置。</p>
          {view && <p>{WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(view.as_of))}</p>}
        </div>
      </div>
      {dialog &&
        dialog.mode === 'view' &&
        (() => {
          const liveDay = (data && data.days.find((row) => row.date === dialog.day.date)) || dialog.day;
          return (
            <Modal
              title={liveDay.date + ' · 日历详情'}
              icon="calendar-days"
              onClose={close}
              footer={
                <>
                  <Button onClick={close}>关闭</Button>
                  <Button icon="square-pen" onClick={() => open({ mode: 'day', day: liveDay })}>
                    维护此日
                  </Button>
                </>
              }
            >
              <div className="modal-b form scroll">
                <Policy value={liveDay} />
              </div>
            </Modal>
          );
        })()}
      {dialog && dialog.mode === 'defaults' && (
        <CalendarDefaultsDialog command={command} onClose={close} settlement={settlement} />
      )}
      {dialog && dialog.mode === 'day' && (
        <CalendarDayDialog
          day={dialog.day}
          monthResult={result}
          monthLoadFailed={monthLoadFailed}
          onMonthRefreshed={publishMonth}
          onMonthLoadFailed={failMonth}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
      {dialog && dialog.mode === 'range' && (
        <CalendarRangeDialog
          month={month}
          defaultPeriods={data && data.default_periods}
          command={command}
          onClose={close}
          settlement={settlement}
        />
      )}
    </section>
  );
}

export { ResourceCalendar };
export default ResourceCalendar;
